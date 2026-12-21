---
name: video
description: Manage multi-track bilingual drama/radio subtitle & video projects, parse timestamped or plain scripts, align timestamps, generate multi-speaker ASS subtitles, and build/run ffmpeg 1080p video renders via antigravity-video-helper.
---

# Antigravity Video Helper

This plugin provides a local zero-dependency Python backend for bilingual radio/drama subtitle authoring and static-image 1080p video muxing.

## Available MCP Tools (Server key: `vid`)

1. `open_video_studio`: Opens the Video & Subtitle Studio MCP App panel (`aux_pane` / `global`) with a lightweight ready payload.
2. `video_run`: Unified pipeline action runner supporting:
   - `check_env`: Probe local `ffmpeg` / `ffprobe` availability and adapter status.
   - `create_project`: Initialize a new multi-track `project.json` atomically.
   - `add_track`: Register a track with title, audio path, cover image path, and optional duration.
   - `import_script`: Auto-detect and parse Format A (timestamped bilingual Markdown) or Format B (plain drama script), updating track cues and high-contrast speaker styles.
   - `align_anchors`: Run `AnchorInterpolateAligner` to produce strictly monotonic, non-overlapping cue timestamps.
   - `export_ass`: Export UTF-8 BOM `.ass` subtitles with per-speaker colors, bilingual stacking, SE/Note styles, and optional fade-in track heading card.
   - `render_video`: Build (with `dry_run=true`) or execute single-track 1080p letterboxed MP4 rendering or multi-track `concat` demuxer merging.
