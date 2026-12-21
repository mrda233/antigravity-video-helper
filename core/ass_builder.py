# -*- coding: utf-8 -*-
"""ASS v4+ bilingual multi-speaker subtitle generator with track heading cards."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .models import Project, SpeakerStyle, SubtitleCue, Track, VideoConfig, atomic_write_text

_HEX_COLOR_RE = re.compile(r"^#?([0-9A-Fa-f]{6})$")
_ASS_COLOR_RE = re.compile(r"^&H[0-9A-Fa-f]{6,8}$")
_BREAK_AFTER_PUNCT = set("。！？，、；：…!?., ")
_NO_LINE_START_PUNCT = set("。！？，、；：”’）」』】")


def hex_to_ass_color(color: str, alpha: int = 0) -> str:
    """Convert #RRGGBB (or existing &H...) to ASS &HAABBGGRR format."""
    raw = str(color or "").strip()
    if _ASS_COLOR_RE.match(raw):
        return raw.upper()
    m = _HEX_COLOR_RE.match(raw)
    if not m:
        return f"&H{alpha & 0xFF:02X}FFFFFF"
    hex_val = m.group(1).upper()
    rr, gg, bb = hex_val[0:2], hex_val[2:4], hex_val[4:6]
    return f"&H{alpha & 0xFF:02X}{bb}{gg}{rr}"


def format_ass_time(sec: Optional[float]) -> str:
    """Format seconds to ASS timestamp H:MM:SS.cc."""
    val = max(0.0, float(sec or 0.0))
    total_cs = int(round(val * 100.0))
    cs = total_cs % 100
    total_s = total_cs // 100
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def escape_ass_text(text: str) -> str:
    """Escape raw subtitle text for safe inclusion in ASS Dialogue events."""
    s = str(text or "")
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace("{", "｛").replace("}", "｝")
    s = s.replace("\n", r"\N")
    return s.strip()


def _estimate_char_width(ch: str, font_size: int, bold: bool = False) -> float:
    code = ord(ch)
    if code < 128 or (0xFF61 <= code <= 0xFF9F):
        w = 0.44 * font_size
    else:
        w = 0.78 * font_size
    if bold:
        w *= 1.04
    return w


def _wrap_ass_segment(seg: str, font_size: int, usable_w: float, bold: bool = False) -> str:
    if not seg:
        return seg
    widths = [_estimate_char_width(ch, font_size, bold) for ch in seg]
    total_w = sum(widths)
    if total_w <= usable_w:
        return seg

    n_lines = max(2, math.ceil(total_w / usable_w))
    target_w = min(usable_w, total_w / n_lines * 1.08)

    parts: List[str] = []
    pos = 0
    length = len(seg)
    while pos < length:
        rem_w = sum(widths[pos:])
        if rem_w <= usable_w:
            parts.append(seg[pos:].rstrip() if pos > 0 else seg[pos:])
            break

        acc = 0.0
        best_punct_idx: Optional[int] = None
        hard_idx = pos + 1
        for i in range(pos, length):
            w_i = widths[i]
            if i > pos and acc + w_i > usable_w:
                break
            acc += w_i
            hard_idx = i + 1
            if 0.65 * target_w <= acc <= usable_w and seg[i] in _BREAK_AFTER_PUNCT:
                next_idx = i + 1
                if next_idx >= length or seg[next_idx] not in _NO_LINE_START_PUNCT:
                    best_punct_idx = next_idx

        cut = best_punct_idx if best_punct_idx is not None else hard_idx
        while cut > pos + 1 and cut < length and seg[cut] in _NO_LINE_START_PUNCT:
            cut -= 1
        if cut <= pos:
            cut = min(length, pos + 1)

        parts.append(seg[pos:cut].rstrip())
        pos = cut
        while pos < length and seg[pos] == " ":
            pos += 1

    return r"\N".join(p for p in parts if p)


def _wrap_ass_text(text: str, font_size: int, max_width_px: int, bold: bool = False) -> str:
    """Insert ASS \\N line breaks to prevent long CJK lines from overflowing the frame."""
    if not text:
        return text
    fs = max(12, int(font_size))
    usable_w = max(320, int(max_width_px * 0.94))
    segments = text.split(r"\N")
    wrapped = [_wrap_ass_segment(seg, fs, float(usable_w), bold=bold) for seg in segments]
    return r"\N".join(wrapped)


def _sanitize_style_name(speaker: str) -> str:
    """Sanitize speaker name so it never contains commas or control chars in ASS Style."""
    cleaned = re.sub(r"[,\r\n\t{}]", "_", str(speaker or "").strip())
    cleaned = re.sub(r"\s+", "_", cleaned)
    return cleaned or "Default"


def _build_style_line(
    name: str,
    fontname: str,
    fontsize: int,
    primary: str,
    secondary: str,
    outline: str,
    back: str,
    bold: bool,
    italic: bool,
    outline_w: float,
    shadow_d: float,
    alignment: int,
    margin_l: int,
    margin_r: int,
    margin_v: int,
) -> str:
    b_flag = -1 if bold else 0
    i_flag = -1 if italic else 0
    return (
        f"Style: {name},{fontname},{fontsize},{primary},{secondary},{outline},{back},"
        f"{b_flag},{i_flag},0,0,100,100,0,0,1,{outline_w:.1f},{shadow_d:.1f},"
        f"{alignment},{margin_l},{margin_r},{margin_v},1"
    )


def build_ass_content(
    track: Track,
    project: Project,
    bilingual: Optional[bool] = None,
    show_track_heading: Optional[bool] = None,
    include_section_headings: bool = False,
    show_speaker_prefix: bool = False,
) -> str:
    """Build complete UTF-8 ASS v4+ subtitle text for a single Track."""
    cfg: VideoConfig = project.video_config
    use_bilingual = cfg.bilingual if bilingual is None else bool(bilingual)
    use_heading = cfg.show_track_heading if show_track_heading is None else bool(show_track_heading)

    # Ensure every speaker in this track has a style
    track_speakers = [c.speaker for c in track.cues if c.cue_type == "dialogue" and c.speaker]
    project.ensure_speaker_styles(track_speakers)

    lines: List[str] = [
        "[Script Info]",
        f"; Generated by antigravity-video-helper",
        f"Title: {project.title} - {track.title}",
        "ScriptType: v4.00+",
        f"PlayResX: {cfg.width}",
        f"PlayResY: {cfg.height}",
        "WrapStyle: 1",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
    ]

    # Built-in base styles
    lines.append(
        _build_style_line(
            name="Default_ZH",
            fontname=cfg.font_zh,
            fontsize=cfg.font_size_zh,
            primary=hex_to_ass_color("#FFFFFF", 0),
            secondary=hex_to_ass_color("#FFFFFF", 0),
            outline=hex_to_ass_color("#111111", 0),
            back=hex_to_ass_color("#000000", 128),
            bold=True,
            italic=False,
            outline_w=cfg.outline_width,
            shadow_d=cfg.shadow_depth,
            alignment=2,
            margin_l=cfg.margin_l,
            margin_r=cfg.margin_r,
            margin_v=cfg.margin_v_zh,
        )
    )
    lines.append(
        _build_style_line(
            name="Default_JA",
            fontname=cfg.font_ja,
            fontsize=cfg.font_size_ja,
            primary=hex_to_ass_color("#E2E8F0", 0),
            secondary=hex_to_ass_color("#E2E8F0", 0),
            outline=hex_to_ass_color("#111111", 0),
            back=hex_to_ass_color("#000000", 128),
            bold=False,
            italic=False,
            outline_w=max(1.5, cfg.outline_width - 0.6),
            shadow_d=cfg.shadow_depth,
            alignment=2,
            margin_l=cfg.margin_l,
            margin_r=cfg.margin_r,
            margin_v=cfg.margin_v_ja,
        )
    )
    lines.append(
        _build_style_line(
            name="SE",
            fontname=cfg.font_zh,
            fontsize=max(26, cfg.font_size_ja),
            primary=hex_to_ass_color("#CBD5E1", 0),
            secondary=hex_to_ass_color("#CBD5E1", 0),
            outline=hex_to_ass_color("#0F172A", 0),
            back=hex_to_ass_color("#000000", 140),
            bold=False,
            italic=True,
            outline_w=2.0,
            shadow_d=1.0,
            alignment=8,
            margin_l=cfg.margin_l,
            margin_r=cfg.margin_r,
            margin_v=max(24, cfg.heading_margin_v + 60),
        )
    )
    lines.append(
        _build_style_line(
            name="Note",
            fontname=cfg.font_zh,
            fontsize=max(24, cfg.font_size_ja - 2),
            primary=hex_to_ass_color("#FDE68A", 0),
            secondary=hex_to_ass_color("#FDE68A", 0),
            outline=hex_to_ass_color("#111111", 0),
            back=hex_to_ass_color("#000000", 140),
            bold=False,
            italic=False,
            outline_w=2.0,
            shadow_d=1.0,
            alignment=7,
            margin_l=cfg.margin_l,
            margin_r=cfg.margin_r,
            margin_v=max(24, cfg.heading_margin_v + 60),
        )
    )
    lines.append(
        _build_style_line(
            name="TrackHeading",
            fontname=cfg.font_zh,
            fontsize=cfg.heading_font_size,
            primary=hex_to_ass_color("#F8FAFC", 0),
            secondary=hex_to_ass_color("#F8FAFC", 0),
            outline=hex_to_ass_color("#0F172A", 0),
            back=hex_to_ass_color("#000000", 128),
            bold=True,
            italic=False,
            outline_w=3.2,
            shadow_d=1.5,
            alignment=8,
            margin_l=cfg.margin_l,
            margin_r=cfg.margin_r,
            margin_v=cfg.heading_margin_v,
        )
    )

    # Per-speaker styles
    speaker_style_map: Dict[str, Tuple[str, str]] = {}
    used_style_names = {"Default_ZH", "Default_JA", "SE", "Note", "TrackHeading"}
    for speaker, style in project.speaker_styles.items():
        base = f"Spk_{_sanitize_style_name(speaker)}"
        zh_name = f"{base}_ZH"
        ja_name = f"{base}_JA"
        suffix = 2
        while zh_name in used_style_names or ja_name in used_style_names:
            zh_name = f"{base}_{suffix}_ZH"
            ja_name = f"{base}_{suffix}_JA"
            suffix += 1
        used_style_names.add(zh_name)
        used_style_names.add(ja_name)
        speaker_style_map[speaker] = (zh_name, ja_name)

        p_col = hex_to_ass_color(style.primary_color, 0)
        o_col = hex_to_ass_color(style.outline_color, 0)
        b_col = hex_to_ass_color(style.back_color, 128)

        lines.append(
            _build_style_line(
                name=zh_name,
                fontname=cfg.font_zh,
                fontsize=cfg.font_size_zh,
                primary=p_col,
                secondary=p_col,
                outline=o_col,
                back=b_col,
                bold=style.bold,
                italic=style.italic,
                outline_w=cfg.outline_width,
                shadow_d=cfg.shadow_depth,
                alignment=2,
                margin_l=cfg.margin_l,
                margin_r=cfg.margin_r,
                margin_v=cfg.margin_v_zh,
            )
        )
        lines.append(
            _build_style_line(
                name=ja_name,
                fontname=cfg.font_ja,
                fontsize=cfg.font_size_ja,
                primary=p_col,
                secondary=p_col,
                outline=o_col,
                back=b_col,
                bold=False,
                italic=style.italic,
                outline_w=max(1.5, cfg.outline_width - 0.6),
                shadow_d=cfg.shadow_depth,
                alignment=2,
                margin_l=cfg.margin_l,
                margin_r=cfg.margin_r,
                margin_v=cfg.margin_v_ja,
            )
        )

    lines.extend(
        [
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
    )

    # Track heading card at start of track
    if use_heading and track.title.strip():
        h_dur = max(0.5, float(cfg.heading_duration_sec))
        if track.duration_sec is not None and track.duration_sec > 0:
            h_dur = min(h_dur, float(track.duration_sec))
        fade_in = min(400, int(h_dur * 200))
        fade_out = min(500, int(h_dur * 250))
        heading_txt = escape_ass_text(track.title)
        lines.append(
            f"Dialogue: 2,{format_ass_time(0.0)},{format_ass_time(h_dur)},"
            f"TrackHeading,,0,0,0,,{{\\fad({fade_in},{fade_out})}}{heading_txt}"
        )

    # Cue events
    for cue in track.cues:
        if cue.cue_type == "heading":
            if include_section_headings and cue.start_sec is not None:
                h_start = float(cue.start_sec)
                h_dur = max(0.5, float(cfg.heading_duration_sec))
                h_end = h_start + h_dur
                if cue.end_sec is not None and cue.end_sec > h_start:
                    h_end = min(h_end, float(cue.end_sec))
                txt = escape_ass_text(cue.text_zh or cue.text_ja)
                if txt:
                    lines.append(
                        f"Dialogue: 2,{format_ass_time(h_start)},{format_ass_time(h_end)},"
                        f"TrackHeading,,0,0,0,,{{\\fad(350,450)}}{txt}"
                    )
            continue

        if cue.start_sec is None or cue.end_sec is None:
            continue

        start_s = format_ass_time(cue.start_sec)
        end_s = format_ass_time(cue.end_sec)

        if cue.cue_type == "se":
            se_txt = escape_ass_text(cue.text_zh or cue.text_ja)
            if se_txt:
                lines.append(f"Dialogue: 1,{start_s},{end_s},SE,,0,0,0,,（SE：{se_txt}）")
            continue

        if cue.cue_type == "note":
            note_txt = escape_ass_text(cue.text_zh or cue.text_ja)
            if note_txt:
                lines.append(f"Dialogue: 1,{start_s},{end_s},Note,,0,0,0,,※ {note_txt}")
            continue

        # Dialogue cue
        zh_style, ja_style = speaker_style_map.get(cue.speaker, ("Default_ZH", "Default_JA"))
        speaker_field = _sanitize_style_name(cue.speaker)
        max_w = max(320, cfg.width - cfg.margin_l - cfg.margin_r)
        zh_raw = _wrap_ass_text(escape_ass_text(cue.text_zh), cfg.font_size_zh, max_w, bold=True)
        ja_raw = _wrap_ass_text(escape_ass_text(cue.text_ja), cfg.font_size_ja, max_w, bold=False)
        prefix = f"{escape_ass_text(cue.speaker)}：" if (show_speaker_prefix and cue.speaker) else ""

        if use_bilingual:
            if zh_raw and ja_raw:
                ja_override = f"{{\\fn{cfg.font_ja}\\fs{cfg.font_size_ja}\\b0}}"
                merged_text = f"{ja_override}{ja_raw}\\N{{\\r}}{prefix}{zh_raw}"
                lines.append(f"Dialogue: 0,{start_s},{end_s},{zh_style},{speaker_field},0,0,0,,{merged_text}")
            elif zh_raw:
                lines.append(f"Dialogue: 0,{start_s},{end_s},{zh_style},{speaker_field},0,0,0,,{prefix}{zh_raw}")
            elif ja_raw:
                lines.append(f"Dialogue: 0,{start_s},{end_s},{zh_style},{speaker_field},0,0,0,,{prefix}{ja_raw}")
        else:
            primary_txt = zh_raw or ja_raw
            if primary_txt:
                lines.append(f"Dialogue: 0,{start_s},{end_s},{zh_style},{speaker_field},0,0,0,,{prefix}{primary_txt}")

    return "\n".join(lines) + "\n"


def export_track_ass(
    track: Track,
    project: Project,
    output_path: Path,
    bilingual: Optional[bool] = None,
    show_track_heading: Optional[bool] = None,
    include_section_headings: bool = False,
    show_speaker_prefix: bool = False,
) -> Path:
    """Atomically write UTF-8 BOM `.ass` subtitle file."""
    content = build_ass_content(
        track=track,
        project=project,
        bilingual=bilingual,
        show_track_heading=show_track_heading,
        include_section_headings=include_section_headings,
        show_speaker_prefix=show_speaker_prefix,
    )
    return atomic_write_text(Path(output_path), content, encoding="utf-8-sig")
