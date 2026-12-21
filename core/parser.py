# -*- coding: utf-8 -*-
"""Bilingual transcript & drama script parser supporting Format A (timestamped MD) and Format B (plain drama)."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .models import DEFAULT_SPEAKER_PALETTE, SpeakerStyle, SubtitleCue

# ---- Timestamp helpers ----

_TS_PATTERN = r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?"
_TS_RE = re.compile(rf"^{_TS_PATTERN}$")


def parse_timestamp(raw: str) -> Optional[float]:
    """Parse mm:ss or hh:mm:ss(.ms) into seconds."""
    m = _TS_RE.match(str(raw or "").strip())
    if not m:
        return None
    hours = int(m.group(1)) if m.group(1) is not None else 0
    minutes = int(m.group(2))
    seconds = int(m.group(3))
    frac = m.group(4)
    ms = int(frac.ljust(3, "0")) / 1000.0 if frac else 0.0
    return hours * 3600.0 + minutes * 60.0 + seconds + ms


# ---- Format A regexes (Timestamped Bilingual Markdown) ----

# Example: ## 开场小剧场（00:00 – 01:51）
_HEADING_MD_RE = re.compile(r"^\s*#{1,4}\s+(.+?)\s*$")
_HEADING_RANGE_RE = re.compile(
    rf"^(?P<title>.+?)\s*[（(]\s*(?P<start>{_TS_PATTERN})\s*[–—\-~～]\s*(?P<end>{_TS_PATTERN})\s*[）)]\s*$"
)

# Example: - **[00:01] 千堂伊織**：I'm dreaming of a...
_FORMAT_A_LINE_RE = re.compile(
    rf"^\s*(?:[-*+]\s+)?(?:\*\*)?\[(?P<ts>{_TS_PATTERN})\]\s*(?P<speaker>[^：:*\r\n]+?)(?:\*\*)?\s*[：:]\s*(?P<text>.*)$"
)

# Translation continuation line:   中文：...
_ZH_CONT_RE = re.compile(
    r"^\s*(?:[-*+]\s+)?(?:\*\*)?(?:中文|中译|译文|翻译|ZH|CN)(?:\*\*)?\s*[：:]\s*(?P<text>.*)$",
    re.IGNORECASE,
)

# ---- Format B regexes (Plain Audio Drama Script) ----

_SE_LINE_RE = re.compile(
    r"^\s*(?:[（(\[【]\s*(?:SE|SFX|音效)\s*[：:\s]\s*(?P<inner>.+?)\s*[）)\]】]|(?:SE|SFX|音效)\s*[：:]\s*(?P<plain>.+))\s*$",
    re.IGNORECASE,
)
_NOTE_LINE_RE = re.compile(
    r"^\s*(?:※\s*(?P<kome>.+)|[（(\[【]\s*(?:注|註|备注|Note)\s*[：:]\s*(?P<inner>.+?)\s*[）)\]】]|(?:注|註|备注|Note)\s*[：:]\s*(?P<plain>.+))\s*$",
    re.IGNORECASE,
)
_FORMAT_B_HEADING_RE = re.compile(
    r"^\s*(?:#{1,4}\s+(?P<md>.+?)|={2,}\s*(?P<eq>.+?)\s*={2,}|【(?P<br>[^】]{1,60})】)\s*$"
)
_FORMAT_B_DIALOGUE_RE = re.compile(
    r"^\s*(?P<speaker>[^：:\r\n「」『』\[\]()（）]{1,36}(?:[（(][^）)]{1,20}[）)])?)\s*[：:]\s*(?P<text>.+?)\s*$"
)
_STAGE_DIR_SUFFIX_RE = re.compile(r"^(?P<base>.+?)\s*(?P<stage>[（(][^）)]{1,24}[）)])\s*$")
_METADATA_BULLET_RE = re.compile(r"^\s*[-*+]\s+\*\*[^\[\]]+\*\*[：:]")
_INVALID_SPEAKER_NUMERIC_RE = re.compile(r"^(?:\d+|\d+\s+.+)$")


@dataclass
class ParseResult:
    format_detected: str
    cues: List[SubtitleCue] = field(default_factory=list)
    headings: List[SubtitleCue] = field(default_factory=list)
    speakers: List[str] = field(default_factory=list)
    speaker_styles: Dict[str, SpeakerStyle] = field(default_factory=dict)
    stats: Dict[str, object] = field(default_factory=dict)


def _normalize_speaker(raw_speaker: str) -> Tuple[str, str]:
    """Split optional trailing stage direction from speaker name.

    Returns (clean_speaker, stage_direction_prefix).
    """
    cleaned = raw_speaker.strip().strip("*").strip()
    m = _STAGE_DIR_SUFFIX_RE.match(cleaned)
    if m:
        base = m.group("base").strip()
        stage = m.group("stage").strip()
        if base:
            return base, stage
    return cleaned, ""


def _strip_outer_quotes(text: str) -> str:
    """Keep quotes intact unless needed; just trim whitespace."""
    return text.strip()


def detect_script_format(text: str) -> str:
    """Detect whether the input script is Format A (timestamped MD) or Format B (plain drama)."""
    ts_hits = 0
    for line in text.splitlines():
        if _FORMAT_A_LINE_RE.match(line):
            ts_hits += 1
            if ts_hits >= 2:
                return "format_a_markdown_ts"
    if ts_hits == 1:
        return "format_a_markdown_ts"
    return "format_b_drama_plain"


def assign_speaker_styles(
    speakers: List[str],
    existing_styles: Optional[Dict[str, SpeakerStyle]] = None,
) -> Dict[str, SpeakerStyle]:
    """Assign high-contrast default ASS styles for speakers not already configured."""
    result: Dict[str, SpeakerStyle] = dict(existing_styles or {})
    used = {s.primary_color.upper() for s in result.values()}
    palette = list(DEFAULT_SPEAKER_PALETTE)
    idx = len(result)
    for spk in speakers:
        name = spk.strip()
        if not name or name in result:
            continue
        chosen = None
        for col in palette:
            if col.upper() not in used:
                chosen = col
                break
        if chosen is None:
            chosen = palette[idx % len(palette)]
        used.add(chosen.upper())
        result[name] = SpeakerStyle(primary_color=chosen)
        idx += 1
    return result


def _parse_format_a(lines: List[str]) -> List[SubtitleCue]:
    cues: List[SubtitleCue] = []
    last_dialogue: Optional[SubtitleCue] = None
    cue_idx = 0

    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        stripped = line.strip()
        if not stripped or stripped == "---" or stripped == "***":
            continue

        # 1. Translation continuation line
        m_zh = _ZH_CONT_RE.match(line)
        if m_zh and last_dialogue is not None:
            zh_text = m_zh.group("text").strip()
            if last_dialogue.text_zh:
                last_dialogue.text_zh = f"{last_dialogue.text_zh} {zh_text}"
            else:
                last_dialogue.text_zh = zh_text
            continue

        # 2. Markdown headings (only ## or ### as section headings; skip top-level # doc title)
        m_head = _HEADING_MD_RE.match(line)
        if m_head:
            hashes = len(stripped) - len(stripped.lstrip("#"))
            if hashes == 1 and not cues:
                # Document title, skip as cue
                last_dialogue = None
                continue
            body = m_head.group(1).strip()
            start_sec: Optional[float] = None
            end_sec: Optional[float] = None
            title = body
            m_rng = _HEADING_RANGE_RE.match(body)
            if m_rng:
                title = m_rng.group("title").strip()
                start_sec = parse_timestamp(m_rng.group("start"))
                end_sec = parse_timestamp(m_rng.group("end"))
            cue = SubtitleCue(
                index=cue_idx,
                cue_type="heading",
                speaker="",
                text_ja=title,
                text_zh=title,
                start_sec=start_sec,
                end_sec=end_sec,
                timestamp_source="anchor" if start_sec is not None else "interpolated",
                anchor_sec=start_sec,
            )
            cues.append(cue)
            cue_idx += 1
            last_dialogue = None
            continue

        # 3. Timestamped dialogue / SE / Note line
        m_a = _FORMAT_A_LINE_RE.match(line)
        if m_a:
            ts_sec = parse_timestamp(m_a.group("ts"))
            raw_speaker = m_a.group("speaker").strip()
            text = _strip_outer_quotes(m_a.group("text"))

            upper_spk = raw_speaker.upper()
            if upper_spk in ("SE", "SFX", "音效"):
                cue = SubtitleCue(
                    index=cue_idx,
                    cue_type="se",
                    speaker="",
                    text_ja=text,
                    text_zh=text,
                    start_sec=ts_sec,
                    end_sec=None,
                    timestamp_source="anchor" if ts_sec is not None else "interpolated",
                    anchor_sec=ts_sec,
                )
                cues.append(cue)
                cue_idx += 1
                last_dialogue = cue
                continue

            if upper_spk in ("NOTE", "注", "註", "备注"):
                cue = SubtitleCue(
                    index=cue_idx,
                    cue_type="note",
                    speaker="",
                    text_ja=text,
                    text_zh=text,
                    start_sec=ts_sec,
                    end_sec=None,
                    timestamp_source="anchor" if ts_sec is not None else "interpolated",
                    anchor_sec=ts_sec,
                )
                cues.append(cue)
                cue_idx += 1
                last_dialogue = cue
                continue

            speaker, stage = _normalize_speaker(raw_speaker)
            if stage and stage not in text:
                text = f"{stage}{text}"
            cue = SubtitleCue(
                index=cue_idx,
                cue_type="dialogue",
                speaker=speaker,
                text_ja=text,
                text_zh="",
                start_sec=ts_sec,
                end_sec=None,
                timestamp_source="anchor" if ts_sec is not None else "interpolated",
                anchor_sec=ts_sec,
            )
            cues.append(cue)
            cue_idx += 1
            last_dialogue = cue
            continue

        # 4. Standalone SE / Note lines inside Format A
        m_se = _SE_LINE_RE.match(line)
        if m_se:
            se_text = (m_se.group("inner") or m_se.group("plain") or "").strip()
            cue = SubtitleCue(
                index=cue_idx,
                cue_type="se",
                speaker="",
                text_ja=se_text,
                text_zh=se_text,
                start_sec=None,
                end_sec=None,
                timestamp_source="interpolated",
            )
            cues.append(cue)
            cue_idx += 1
            last_dialogue = None
            continue

        m_note = _NOTE_LINE_RE.match(line)
        if m_note:
            note_text = (m_note.group("kome") or m_note.group("inner") or m_note.group("plain") or "").strip()
            cue = SubtitleCue(
                index=cue_idx,
                cue_type="note",
                speaker="",
                text_ja=note_text,
                text_zh=note_text,
                start_sec=None,
                end_sec=None,
                timestamp_source="interpolated",
            )
            cues.append(cue)
            cue_idx += 1
            last_dialogue = None
            continue

        # Skip header metadata bullet lines (e.g., - **音频文件**：...)
        if _METADATA_BULLET_RE.match(line):
            continue

    return cues


def _parse_format_b(lines: List[str]) -> List[SubtitleCue]:
    cues: List[SubtitleCue] = []
    last_dialogue: Optional[SubtitleCue] = None
    cue_idx = 0

    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        stripped = line.strip()
        if not stripped or stripped in ("---", "***"):
            last_dialogue = None
            continue

        # 1. Explicit translation continuation line
        m_zh = _ZH_CONT_RE.match(line)
        if m_zh and last_dialogue is not None:
            zh_text = m_zh.group("text").strip()
            if last_dialogue.text_zh:
                last_dialogue.text_zh = f"{last_dialogue.text_zh} {zh_text}"
            else:
                last_dialogue.text_zh = zh_text
            continue

        # 2. SE line (must check BEFORE generic dialogue/heading so [SE ...] / （SE：...） match SE)
        m_se = _SE_LINE_RE.match(line)
        if m_se:
            se_text = (m_se.group("inner") or m_se.group("plain") or "").strip()
            cues.append(
                SubtitleCue(
                    index=cue_idx,
                    cue_type="se",
                    speaker="",
                    text_ja=se_text,
                    text_zh=se_text,
                    start_sec=None,
                    end_sec=None,
                    timestamp_source="interpolated",
                )
            )
            cue_idx += 1
            last_dialogue = None
            continue

        # 3. Note line
        m_note = _NOTE_LINE_RE.match(line)
        if m_note:
            note_text = (m_note.group("kome") or m_note.group("inner") or m_note.group("plain") or "").strip()
            cues.append(
                SubtitleCue(
                    index=cue_idx,
                    cue_type="note",
                    speaker="",
                    text_ja=note_text,
                    text_zh=note_text,
                    start_sec=None,
                    end_sec=None,
                    timestamp_source="interpolated",
                )
            )
            cue_idx += 1
            last_dialogue = None
            continue

        # 4. Heading line
        m_head = _FORMAT_B_HEADING_RE.match(line)
        if m_head:
            title = (m_head.group("md") or m_head.group("eq") or m_head.group("br") or "").strip()
            cues.append(
                SubtitleCue(
                    index=cue_idx,
                    cue_type="heading",
                    speaker="",
                    text_ja=title,
                    text_zh=title,
                    start_sec=None,
                    end_sec=None,
                    timestamp_source="interpolated",
                )
            )
            cue_idx += 1
            last_dialogue = None
            continue

        # 5. Dialogue line: 角色名：「台词」 or 角色名：台词
        m_dlg = _FORMAT_B_DIALOGUE_RE.match(line)
        if m_dlg:
            raw_speaker = m_dlg.group("speaker").strip()
            speaker, stage = _normalize_speaker(raw_speaker)
            if _INVALID_SPEAKER_NUMERIC_RE.match(raw_speaker) or _INVALID_SPEAKER_NUMERIC_RE.match(speaker):
                m_dlg = None
        if m_dlg:
            text = _strip_outer_quotes(m_dlg.group("text"))
            if stage and stage not in text:
                text = f"{stage}{text}"
            cue = SubtitleCue(
                index=cue_idx,
                cue_type="dialogue",
                speaker=speaker,
                text_ja=text,
                text_zh="",
                start_sec=None,
                end_sec=None,
                timestamp_source="interpolated",
            )
            cues.append(cue)
            cue_idx += 1
            last_dialogue = cue
            continue

        # 6. Implicit translation line right after a dialogue cue (unprefixed Chinese line)
        if last_dialogue is not None and not last_dialogue.text_zh:
            last_dialogue.text_zh = stripped
            last_dialogue = None
            continue

        # Fallback: treat standalone unrecognized text as note
        cues.append(
            SubtitleCue(
                index=cue_idx,
                cue_type="note",
                speaker="",
                text_ja=stripped,
                text_zh=stripped,
                start_sec=None,
                end_sec=None,
                timestamp_source="interpolated",
            )
        )
        cue_idx += 1
        last_dialogue = None

    return cues


def parse_script_text(
    text: str,
    existing_styles: Optional[Dict[str, SpeakerStyle]] = None,
    force_format: Optional[str] = None,
) -> ParseResult:
    """Auto-detect and parse Format A or Format B script text into SubtitleCues."""
    t0 = time.perf_counter()
    fmt = force_format or detect_script_format(text)
    lines = text.splitlines()
    if fmt == "format_a_markdown_ts":
        cues = _parse_format_a(lines)
    else:
        fmt = "format_b_drama_plain"
        cues = _parse_format_b(lines)

    speakers: List[str] = []
    seen = set()
    headings: List[SubtitleCue] = []
    dialogue_count = 0
    se_count = 0
    note_count = 0

    for c in cues:
        if c.cue_type == "dialogue":
            dialogue_count += 1
            if c.speaker and c.speaker not in seen:
                seen.add(c.speaker)
                speakers.append(c.speaker)
        elif c.cue_type == "heading":
            headings.append(c)
        elif c.cue_type == "se":
            se_count += 1
        elif c.cue_type == "note":
            note_count += 1

    styles = assign_speaker_styles(speakers, existing_styles=existing_styles)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    return ParseResult(
        format_detected=fmt,
        cues=cues,
        headings=headings,
        speakers=speakers,
        speaker_styles=styles,
        stats={
            "format_detected": fmt,
            "total_cues": len(cues),
            "dialogue_count": dialogue_count,
            "heading_count": len(headings),
            "se_count": se_count,
            "note_count": note_count,
            "speaker_count": len(speakers),
            "elapsed_ms": elapsed_ms,
        },
    )


def parse_script_file(
    path: Path,
    existing_styles: Optional[Dict[str, SpeakerStyle]] = None,
    force_format: Optional[str] = None,
) -> ParseResult:
    """Read UTF-8 (with or without BOM) script file and parse it."""
    text = Path(path).read_text(encoding="utf-8-sig")
    return parse_script_text(text, existing_styles=existing_styles, force_format=force_format)
