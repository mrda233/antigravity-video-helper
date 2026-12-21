# -*- coding: utf-8 -*-
"""Data models and atomic project.json persistence for antigravity-video-helper."""

from __future__ import annotations

import datetime
import json
import os
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

VALID_CUE_TYPES = ("dialogue", "se", "note", "heading")
VALID_TIMESTAMP_SOURCES = ("anchor", "interpolated", "aligned", "manual")
VALID_TRACK_STATUSES = ("pending", "parsed", "aligned", "rendered")
VALID_CANVAS_MODES = ("auto", "preset", "custom")
VALID_FIT_MODES = ("contain", "blur", "cover")


def _clamp_even_dim(val: Any, default: int) -> int:
    try:
        iv = int(round(float(val)))
    except (TypeError, ValueError):
        iv = default
    iv = max(320, min(3840, iv))
    return (iv // 2) * 2

# High-contrast colorblind-friendly palette (#RRGGBB) for auto-assigned speakers
DEFAULT_SPEAKER_PALETTE = (
    "#FFFFFF",  # Crisp White
    "#FFD166",  # Warm Amber
    "#7DD3FC",  # Sky Blue
    "#F9A8D4",  # Soft Pink
    "#86EFAC",  # Mint Green
    "#C4B5FD",  # Lavender
    "#FDBA74",  # Peach Orange
    "#5EEAD4",  # Teal
    "#FCA5A5",  # Coral Red
    "#E2E8F0",  # Cool Silver
)


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> Path:
    """Atomically write text using temp file + flush + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(target))
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return target


def atomic_write_json(path: Path, payload: Any) -> Path:
    """Atomically write formatted UTF-8 JSON."""
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    return atomic_write_text(path, text, encoding="utf-8")


@dataclass
class VideoConfig:
    width: int = 1920
    height: int = 1080
    fps: int = 15
    bilingual: bool = True
    font_zh: str = "Microsoft YaHei"
    font_ja: str = "Yu Gothic UI"
    font_size_zh: int = 56
    font_size_ja: int = 34
    margin_v_zh: int = 44
    margin_v_ja: int = 108
    margin_l: int = 60
    margin_r: int = 60
    outline_width: float = 2.8
    shadow_depth: float = 1.2
    show_track_heading: bool = True
    heading_duration_sec: float = 4.0
    heading_font_size: int = 48
    heading_margin_v: int = 42
    canvas_mode: str = "auto"
    fit_mode: str = "contain"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "width": _clamp_even_dim(self.width, 1920),
            "height": _clamp_even_dim(self.height, 1080),
            "fps": int(self.fps),
            "bilingual": bool(self.bilingual),
            "font_zh": str(self.font_zh),
            "font_ja": str(self.font_ja),
            "font_size_zh": int(self.font_size_zh),
            "font_size_ja": int(self.font_size_ja),
            "margin_v_zh": int(self.margin_v_zh),
            "margin_v_ja": int(self.margin_v_ja),
            "margin_l": int(self.margin_l),
            "margin_r": int(self.margin_r),
            "outline_width": float(self.outline_width),
            "shadow_depth": float(self.shadow_depth),
            "show_track_heading": bool(self.show_track_heading),
            "heading_duration_sec": float(self.heading_duration_sec),
            "heading_font_size": int(self.heading_font_size),
            "heading_margin_v": int(self.heading_margin_v),
            "canvas_mode": self.canvas_mode if self.canvas_mode in VALID_CANVAS_MODES else "auto",
            "fit_mode": self.fit_mode if self.fit_mode in VALID_FIT_MODES else "contain",
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "VideoConfig":
        if not isinstance(data, dict):
            return cls()
        defaults = cls()
        cm = str(data.get("canvas_mode", defaults.canvas_mode) or defaults.canvas_mode).strip().lower()
        fm = str(data.get("fit_mode", defaults.fit_mode) or defaults.fit_mode).strip().lower()
        return cls(
            width=_clamp_even_dim(data.get("width", defaults.width), defaults.width),
            height=_clamp_even_dim(data.get("height", defaults.height), defaults.height),
            fps=int(data.get("fps", defaults.fps)),
            bilingual=bool(data.get("bilingual", defaults.bilingual)),
            font_zh=str(data.get("font_zh", defaults.font_zh)),
            font_ja=str(data.get("font_ja", defaults.font_ja)),
            font_size_zh=int(data.get("font_size_zh", defaults.font_size_zh)),
            font_size_ja=int(data.get("font_size_ja", defaults.font_size_ja)),
            margin_v_zh=int(data.get("margin_v_zh", defaults.margin_v_zh)),
            margin_v_ja=int(data.get("margin_v_ja", defaults.margin_v_ja)),
            margin_l=int(data.get("margin_l", defaults.margin_l)),
            margin_r=int(data.get("margin_r", defaults.margin_r)),
            outline_width=float(data.get("outline_width", defaults.outline_width)),
            shadow_depth=float(data.get("shadow_depth", defaults.shadow_depth)),
            show_track_heading=bool(data.get("show_track_heading", defaults.show_track_heading)),
            heading_duration_sec=float(data.get("heading_duration_sec", defaults.heading_duration_sec)),
            heading_font_size=int(data.get("heading_font_size", defaults.heading_font_size)),
            heading_margin_v=int(data.get("heading_margin_v", defaults.heading_margin_v)),
            canvas_mode=cm if cm in VALID_CANVAS_MODES else defaults.canvas_mode,
            fit_mode=fm if fm in VALID_FIT_MODES else defaults.fit_mode,
        )


@dataclass
class SpeakerStyle:
    primary_color: str = "#FFFFFF"
    outline_color: str = "#111111"
    back_color: str = "#000000"
    bold: bool = True
    italic: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "primary_color": str(self.primary_color),
            "outline_color": str(self.outline_color),
            "back_color": str(self.back_color),
            "bold": bool(self.bold),
            "italic": bool(self.italic),
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "SpeakerStyle":
        if not isinstance(data, dict):
            return cls()
        return cls(
            primary_color=str(data.get("primary_color", "#FFFFFF")),
            outline_color=str(data.get("outline_color", "#111111")),
            back_color=str(data.get("back_color", "#000000")),
            bold=bool(data.get("bold", True)),
            italic=bool(data.get("italic", False)),
        )


@dataclass
class SubtitleCue:
    index: int
    cue_type: str = "dialogue"
    speaker: str = ""
    text_ja: str = ""
    text_zh: str = ""
    start_sec: Optional[float] = None
    end_sec: Optional[float] = None
    timestamp_source: str = "anchor"
    anchor_sec: Optional[float] = None

    def __post_init__(self) -> None:
        if self.cue_type not in VALID_CUE_TYPES:
            raise ValueError(f"Invalid cue_type: {self.cue_type!r}")
        if self.timestamp_source not in VALID_TIMESTAMP_SOURCES:
            raise ValueError(f"Invalid timestamp_source: {self.timestamp_source!r}")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": int(self.index),
            "cue_type": self.cue_type,
            "speaker": self.speaker,
            "text_ja": self.text_ja,
            "text_zh": self.text_zh,
            "start_sec": None if self.start_sec is None else round(float(self.start_sec), 3),
            "end_sec": None if self.end_sec is None else round(float(self.end_sec), 3),
            "timestamp_source": self.timestamp_source,
            "anchor_sec": None if self.anchor_sec is None else round(float(self.anchor_sec), 3),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SubtitleCue":
        return cls(
            index=int(data.get("index", 0)),
            cue_type=str(data.get("cue_type", "dialogue")),
            speaker=str(data.get("speaker", "")),
            text_ja=str(data.get("text_ja", "")),
            text_zh=str(data.get("text_zh", "")),
            start_sec=None if data.get("start_sec") is None else float(data["start_sec"]),
            end_sec=None if data.get("end_sec") is None else float(data["end_sec"]),
            timestamp_source=str(data.get("timestamp_source", "anchor")),
            anchor_sec=None if data.get("anchor_sec") is None else float(data["anchor_sec"]),
        )


@dataclass
class Track:
    track_id: str
    order: int
    title: str
    subtitle: str = ""
    audio_path: str = ""
    duration_sec: Optional[float] = None
    cover_image_path: str = ""
    script_path: str = ""
    cues: List[SubtitleCue] = field(default_factory=list)
    status: str = "pending"

    def __post_init__(self) -> None:
        if self.status not in VALID_TRACK_STATUSES:
            raise ValueError(f"Invalid track status: {self.status!r}")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "track_id": self.track_id,
            "order": int(self.order),
            "title": self.title,
            "subtitle": self.subtitle,
            "audio_path": self.audio_path,
            "duration_sec": None if self.duration_sec is None else round(float(self.duration_sec), 3),
            "cover_image_path": self.cover_image_path,
            "script_path": self.script_path,
            "cues": [c.to_dict() for c in self.cues],
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Track":
        raw_cues = data.get("cues") or []
        return cls(
            track_id=str(data.get("track_id") or f"trk_{uuid.uuid4().hex[:8]}"),
            order=int(data.get("order", 0)),
            title=str(data.get("title", "")),
            subtitle=str(data.get("subtitle", "") or ""),
            audio_path=str(data.get("audio_path", "")),
            duration_sec=None if data.get("duration_sec") is None else float(data["duration_sec"]),
            cover_image_path=str(data.get("cover_image_path", "")),
            script_path=str(data.get("script_path", "")),
            cues=[SubtitleCue.from_dict(c) for c in raw_cues if isinstance(c, dict)],
            status=str(data.get("status", "pending")),
        )


@dataclass
class Project:
    project_id: str
    title: str
    output_dir: str
    video_config: VideoConfig = field(default_factory=VideoConfig)
    speaker_styles: Dict[str, SpeakerStyle] = field(default_factory=dict)
    tracks: List[Track] = field(default_factory=list)
    schema_version: str = "1.0"
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def get_track(self, track_id: str) -> Optional[Track]:
        for t in self.tracks:
            if t.track_id == track_id:
                return t
        return None

    def ensure_speaker_styles(self, speakers: List[str]) -> Dict[str, SpeakerStyle]:
        """Assign high-contrast default styles for any speaker not yet configured."""
        used_colors = {s.primary_color.upper() for s in self.speaker_styles.values()}
        palette = list(DEFAULT_SPEAKER_PALETTE)
        next_idx = len(self.speaker_styles)
        for spk in speakers:
            name = str(spk or "").strip()
            if not name or name in self.speaker_styles:
                continue
            chosen = None
            for col in palette:
                if col.upper() not in used_colors:
                    chosen = col
                    break
            if chosen is None:
                chosen = palette[next_idx % len(palette)]
            used_colors.add(chosen.upper())
            self.speaker_styles[name] = SpeakerStyle(primary_color=chosen)
            next_idx += 1
        return self.speaker_styles

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "project_id": self.project_id,
            "title": self.title,
            "output_dir": self.output_dir,
            "video_config": self.video_config.to_dict(),
            "speaker_styles": {k: v.to_dict() for k, v in self.speaker_styles.items()},
            "tracks": [t.to_dict() for t in sorted(self.tracks, key=lambda x: x.order)],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Project":
        raw_styles = data.get("speaker_styles") or {}
        styles = {
            str(k): SpeakerStyle.from_dict(v)
            for k, v in raw_styles.items()
            if isinstance(v, dict)
        }
        raw_tracks = data.get("tracks") or []
        tracks = [Track.from_dict(t) for t in raw_tracks if isinstance(t, dict)]
        tracks.sort(key=lambda x: x.order)
        return cls(
            project_id=str(data.get("project_id") or f"proj_{uuid.uuid4().hex[:8]}"),
            title=str(data.get("title", "Untitled Project")),
            output_dir=str(data.get("output_dir", "")),
            video_config=VideoConfig.from_dict(data.get("video_config")),
            speaker_styles=styles,
            tracks=tracks,
            schema_version=str(data.get("schema_version", "1.0")),
            created_at=str(data.get("created_at") or utc_now_iso()),
            updated_at=str(data.get("updated_at") or utc_now_iso()),
        )


def new_project(title: str, output_dir: str, project_id: Optional[str] = None) -> Project:
    now = utc_now_iso()
    return Project(
        project_id=project_id or f"proj_{uuid.uuid4().hex[:8]}",
        title=title,
        output_dir=str(output_dir),
        created_at=now,
        updated_at=now,
    )


def save_project(project: Project, path: Path) -> Path:
    project.updated_at = utc_now_iso()
    return atomic_write_json(Path(path), project.to_dict())


def load_project(path: Path) -> Project:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid project.json root in {path}")
    return Project.from_dict(raw)
