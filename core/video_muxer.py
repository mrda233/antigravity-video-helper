# -*- coding: utf-8 -*-
"""ffmpeg / ffprobe environment probing and single/multi-track video muxing."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .models import VideoConfig, atomic_write_text

_NVENC_CACHE: Dict[str, bool] = {}


def _format_eta(sec: float) -> str:
    if sec < 1.0:
        return "即将完成"
    total = int(round(sec))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _probe_binary_version(exe_path: str) -> Optional[str]:
    try:
        proc = subprocess.run(
            [exe_path, "-version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            first_line = (proc.stdout or "").splitlines()
            if first_line:
                return first_line[0].strip()
    except Exception:
        return None
    return None


def _probe_nvenc_available(exe_path: str) -> bool:
    """Detect whether h264_nvenc is compiled in AND usable on the current GPU driver (cached)."""
    key = str(Path(exe_path).resolve()) if exe_path else ""
    if not key:
        return False
    if key in _NVENC_CACHE:
        return _NVENC_CACHE[key]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    ok = False
    try:
        enc_proc = subprocess.run(
            [key, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=creationflags,
        )
        if enc_proc.returncode == 0 and "h264_nvenc" in (enc_proc.stdout or ""):
            test_proc = subprocess.run(
                [
                    key,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=256x256:r=15",
                    "-t",
                    "0.1",
                    "-c:v",
                    "h264_nvenc",
                    "-f",
                    "null",
                    "-",
                ],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=creationflags,
            )
            ok = test_proc.returncode == 0
    except Exception:
        ok = False
    _NVENC_CACHE[key] = ok
    return ok


def detect_media_tools(custom_ffmpeg: Optional[str] = None) -> Dict[str, Any]:
    """Detect local ffmpeg and ffprobe paths & versions without failing if absent."""
    ffmpeg_path: Optional[str] = None
    ffprobe_path: Optional[str] = None

    if custom_ffmpeg and str(custom_ffmpeg).strip():
        cand = Path(str(custom_ffmpeg).strip())
        if cand.is_file():
            ffmpeg_path = str(cand.resolve())
            sib_probe = cand.parent / ("ffprobe.exe" if os.name == "nt" else "ffprobe")
            if sib_probe.is_file():
                ffprobe_path = str(sib_probe.resolve())

    if not ffmpeg_path:
        ffmpeg_path = shutil.which("ffmpeg")
    if not ffprobe_path:
        ffprobe_path = shutil.which("ffprobe")

    # Check common Windows install locations if PATH missed them
    if os.name == "nt" and (not ffmpeg_path or not ffprobe_path):
        common_dirs = [
            Path("C:/ffmpeg/bin"),
            Path("C:/Program Files/ffmpeg/bin"),
            Path.home() / "scoop" / "shims",
            Path.home() / "miniconda3" / "Library" / "bin",
        ]
        for d in common_dirs:
            if not ffmpeg_path and (d / "ffmpeg.exe").is_file():
                ffmpeg_path = str((d / "ffmpeg.exe").resolve())
            if not ffprobe_path and (d / "ffprobe.exe").is_file():
                ffprobe_path = str((d / "ffprobe.exe").resolve())

    ffmpeg_ver = _probe_binary_version(ffmpeg_path) if ffmpeg_path else None
    ffprobe_ver = _probe_binary_version(ffprobe_path) if ffprobe_path else None
    ffmpeg_ok = bool(ffmpeg_path and ffmpeg_ver)
    nvenc_ok = _probe_nvenc_available(ffmpeg_path) if (ffmpeg_ok and ffmpeg_path) else False

    return {
        "ffmpeg_found": ffmpeg_ok,
        "ffmpeg_path": ffmpeg_path or "",
        "ffmpeg_version": ffmpeg_ver or "",
        "ffprobe_found": bool(ffprobe_path and ffprobe_ver),
        "ffprobe_path": ffprobe_path or "",
        "ffprobe_version": ffprobe_ver or "",
        "nvenc_available": nvenc_ok,
        "ready": ffmpeg_ok,
    }


def escape_ffmpeg_filter_path(path: str) -> str:
    """Escape a filesystem path for use inside an ffmpeg filter graph option like ass='...'."""
    norm = str(path).replace("\\", "/")
    norm = norm.replace(":", r"\:")
    norm = norm.replace("'", r"\'")
    return norm


def compute_auto_canvas_size(img_w: int, img_h: int) -> Tuple[int, int]:
    """Normalize source image dimensions to an even HD canvas preserving aspect ratio."""
    w0 = max(1, int(img_w or 0))
    h0 = max(1, int(img_h or 0))
    ratio = w0 / h0
    if ratio >= 1.0:
        # Landscape / square: base height 1080, width capped at 1920
        target_h = 1080.0
        target_w = target_h * ratio
        if target_w > 1920.0:
            target_w = 1920.0
            target_h = target_w / ratio
    else:
        # Portrait: base width 1080, height capped at 1920
        target_w = 1080.0
        target_h = target_w / ratio
        if target_h > 1920.0:
            target_h = 1920.0
            target_w = target_h * ratio
    out_w = max(320, min(3840, (int(round(target_w)) // 2) * 2))
    out_h = max(320, min(3840, (int(round(target_h)) // 2) * 2))
    return (out_w, out_h)


def probe_image_size(image_path: str, ffprobe_path: str = "ffprobe") -> Optional[Tuple[int, int]]:
    """Probe cover image natural (width, height) via ffprobe."""
    p = str(image_path or "").strip()
    if not p or not Path(p).is_file():
        return None
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            [
                ffprobe_path or "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "csv=s=x:p=0",
                p,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=creationflags,
        )
        if proc.returncode != 0:
            return None
        line = (proc.stdout or "").strip().splitlines()
        if not line:
            return None
        parts = line[0].strip().lower().split("x")
        if len(parts) != 2:
            return None
        iw, ih = int(parts[0]), int(parts[1])
        if iw > 0 and ih > 0:
            return (iw, ih)
    except Exception:
        return None
    return None


def _prepare_prescaled_cover_png(
    ffmpeg_path: str,
    image_path: str,
    width: int,
    height: int,
    cache_dir: Path,
    fit_mode: str = "contain",
) -> Optional[Path]:
    """Pre-scale/fit a static cover image once into a target-resolution PNG under .preview_cache."""
    mode = fit_mode if fit_mode in ("contain", "blur", "cover") else "contain"
    try:
        src = Path(image_path)
        st = src.stat()
        key_raw = f"{str(src.resolve())}|{st.st_size}|{st.st_mtime_ns}|{width}x{height}|{mode}"
        digest = hashlib.sha1(key_raw.encode("utf-8")).hexdigest()[:16]
        cache_dir.mkdir(parents=True, exist_ok=True)
        out_png = cache_dir / f"cover_{digest}_{width}x{height}_{mode}.png"
        if out_png.is_file() and out_png.stat().st_size > 0:
            return out_png
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        if mode == "blur":
            fc = (
                f"[0:v]split=2[bg][fg];"
                f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},boxblur=24:4,eq=brightness=-0.12:saturation=0.9[bg2];"
                f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease[fg2];"
                f"[bg2][fg2]overlay=(W-w)/2:(H-h)/2,setsar=1"
            )
            filter_args = ["-filter_complex", fc]
        elif mode == "cover":
            vf = f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},setsar=1"
            filter_args = ["-vf", vf]
        else:
            vf = (
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,"
                f"setsar=1"
            )
            filter_args = ["-vf", vf]
        proc = subprocess.run(
            [
                ffmpeg_path,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(src),
                *filter_args,
                "-frames:v",
                "1",
                str(out_png),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=creationflags,
        )
        if proc.returncode == 0 and out_png.is_file() and out_png.stat().st_size > 0:
            return out_png
    except Exception:
        return None
    return None


def build_single_track_command(
    image_path: str,
    audio_path: str,
    ass_path: str,
    output_path: str,
    video_config: Optional[VideoConfig] = None,
    ffmpeg_path: str = "ffmpeg",
    use_nvenc: bool = False,
    pre_scaled: bool = False,
) -> List[str]:
    """Build ffmpeg command list for static image (or solid black) + audio + hard-burned ASS."""
    cfg = video_config or VideoConfig()
    w, h, fps = int(cfg.width), int(cfg.height), int(cfg.fps)
    fit_mode = getattr(cfg, "fit_mode", "contain")
    if fit_mode not in ("contain", "blur", "cover"):
        fit_mode = "contain"
    escaped_ass = escape_ffmpeg_filter_path(ass_path)
    has_image = bool(str(image_path or "").strip())

    cmd: List[str] = [ffmpeg_path or "ffmpeg", "-y"]
    use_blur_complex = False
    if has_image:
        cmd.extend(["-i", str(image_path)])
        if pre_scaled:
            vf = f"format=yuv420p,loop=loop=-1:size=1:start=0,setpts=N/({fps}*TB),ass='{escaped_ass}'"
        elif fit_mode == "blur":
            use_blur_complex = True
            vf = (
                f"[0:v]split=2[bg][fg];"
                f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h},boxblur=24:4,eq=brightness=-0.12:saturation=0.9[bg2];"
                f"[fg]scale={w}:{h}:force_original_aspect_ratio=decrease[fg2];"
                f"[bg2][fg2]overlay=(W-w)/2:(H-h)/2,setsar=1,"
                f"format=yuv420p,loop=loop=-1:size=1:start=0,setpts=N/({fps}*TB),ass='{escaped_ass}'[vout]"
            )
        elif fit_mode == "cover":
            vf = (
                f"scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h},"
                f"setsar=1,"
                f"format=yuv420p,"
                f"loop=loop=-1:size=1:start=0,"
                f"setpts=N/({fps}*TB),"
                f"ass='{escaped_ass}'"
            )
        else:
            vf = (
                f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,"
                f"setsar=1,"
                f"format=yuv420p,"
                f"loop=loop=-1:size=1:start=0,"
                f"setpts=N/({fps}*TB),"
                f"ass='{escaped_ass}'"
            )
    else:
        cmd.extend(
            [
                "-f",
                "lavfi",
                "-i",
                f"color=c=black:s={w}x{h}:r={fps}",
            ]
        )
        vf = f"setsar=1,ass='{escaped_ass}'"

    if use_blur_complex:
        cmd.extend(["-i", str(audio_path), "-filter_complex", vf, "-map", "[vout]", "-map", "1:a"])
    else:
        cmd.extend(["-i", str(audio_path), "-vf", vf])
    if use_nvenc:
        cmd.extend(
            [
                "-c:v",
                "h264_nvenc",
                "-preset",
                "p1",
                "-rc",
                "vbr",
                "-cq",
                "24",
                "-b:v",
                "0",
                "-pix_fmt",
                "yuv420p",
            ]
        )
    else:
        cmd.extend(
            [
                "-c:v",
                "libx264",
                "-tune",
                "stillimage",
                "-preset",
                "superfast",
                "-crf",
                "23",
                "-pix_fmt",
                "yuv420p",
            ]
        )

    cmd.extend(
        [
            "-r",
            str(fps),
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-shortest",
            str(output_path),
        ]
    )
    return cmd


def _run_ffmpeg_once(
    cmd: List[str],
    output_path: str,
    timeout_sec: int,
    progress_cb: Optional[Callable[[float, str], None]],
    duration_sec: Optional[float],
    enc_label: str,
) -> Dict[str, Any]:
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    if progress_cb is None:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
        return {
            "ok": proc.returncode == 0,
            "dry_run": False,
            "returncode": proc.returncode,
            "command": cmd,
            "output_path": str(output_path),
            "stderr_tail": (proc.stderr or "")[-1200:],
        }

    # Streaming progress mode via ffmpeg -progress pipe:2 -nostats
    run_cmd = cmd[:-1] + ["-progress", "pipe:2", "-nostats", cmd[-1]]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = subprocess.Popen(
        run_cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
    )
    start_mono = time.monotonic()
    timed_out = False

    def _kill_timeout() -> None:
        nonlocal timed_out
        if proc.poll() is None:
            timed_out = True
            try:
                proc.kill()
            except OSError:
                pass

    timer = threading.Timer(timeout_sec, _kill_timeout)
    timer.daemon = True
    timer.start()
    stderr_lines: List[str] = []
    dur = float(duration_sec) if duration_sec and duration_sec > 0 else 0.0
    last_pct = -1.0
    last_speed = ""
    try:
        if proc.stderr is not None:
            for raw_line in proc.stderr:
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("speed="):
                    sp = line.split("=", 1)[1].strip()
                    if sp and sp != "N/A":
                        last_speed = sp
                elif line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                    val_str = line.split("=", 1)[1].strip()
                    if val_str and val_str != "N/A":
                        try:
                            out_us = float(val_str)
                            out_sec = out_us / 1_000_000.0
                            if dur > 0:
                                pct = max(0.0, min(99.0, (out_sec / dur) * 100.0))
                                if pct - last_pct >= 0.5 or pct >= 99.0:
                                    last_pct = pct
                                    sp_part = f" · {last_speed}" if last_speed else ""
                                    eta_sec: Optional[float] = None
                                    elapsed = time.monotonic() - start_mono
                                    if out_sec >= 5.0 and elapsed >= 1.5:
                                        eta_sec = max(0.0, elapsed * (dur - out_sec) / out_sec)
                                    elif last_speed:
                                        try:
                                            sp_val = float(last_speed.rstrip("xX"))
                                            if sp_val > 0.05:
                                                eta_sec = max(0.0, (dur - out_sec) / sp_val)
                                        except ValueError:
                                            eta_sec = None
                                    if eta_sec is not None:
                                        eta_part = f" · 预计剩余 {_format_eta(eta_sec)}"
                                    else:
                                        eta_part = " · 计算剩余时间..."
                                    progress_cb(
                                        pct,
                                        f"正在压制 [{enc_label}] {pct:.0f}%{sp_part}{eta_part}",
                                    )
                        except Exception:
                            pass
                elif not any(
                    line.startswith(pfx)
                    for pfx in (
                        "frame=",
                        "fps=",
                        "stream_",
                        "bitrate=",
                        "total_size=",
                        "out_time=",
                        "dup_frames=",
                        "drop_frames=",
                        "progress=",
                    )
                ):
                    stderr_lines.append(line)
        proc.wait()
    finally:
        timer.cancel()
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except OSError:
                pass

    if timed_out:
        return {
            "ok": False,
            "dry_run": False,
            "returncode": -1,
            "command": run_cmd,
            "output_path": str(output_path),
            "error": f"ffmpeg render timed out after {timeout_sec}s",
            "stderr_tail": "\n".join(stderr_lines)[-1200:],
        }

    return {
        "ok": proc.returncode == 0,
        "dry_run": False,
        "returncode": proc.returncode,
        "command": run_cmd,
        "output_path": str(output_path),
        "stderr_tail": "\n".join(stderr_lines)[-1200:],
    }


def render_single_track(
    image_path: str,
    audio_path: str,
    ass_path: str,
    output_path: str,
    video_config: Optional[VideoConfig] = None,
    ffmpeg_path: Optional[str] = None,
    dry_run: bool = False,
    timeout_sec: int = 3600,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    duration_sec: Optional[float] = None,
    use_nvenc: Optional[bool] = None,
) -> Dict[str, Any]:
    """Build and optionally execute single-track render command (supports empty image_path as solid black)."""
    required_fields = [
        name
        for name, val in (
            ("audio_path", audio_path),
            ("ass_path", ass_path),
        )
        if not str(val or "").strip()
    ]
    if required_fields:
        return {
            "ok": False,
            "dry_run": bool(dry_run),
            "error": f"Missing required input path(s): {', '.join(required_fields)}",
            "output_path": str(output_path),
        }

    has_image = bool(str(image_path or "").strip())
    if not dry_run:
        to_check = [("audio_path", audio_path), ("ass_path", ass_path)]
        if has_image:
            to_check.insert(0, ("image_path", image_path))
        missing_files = [
            f"{name}={val}"
            for name, val in to_check
            if not Path(str(val)).is_file()
        ]
        if missing_files:
            return {
                "ok": False,
                "dry_run": False,
                "error": f"Input file(s) not found: {'; '.join(missing_files)}",
                "output_path": str(output_path),
            }

    cfg = video_config or VideoConfig()
    detected = detect_media_tools(custom_ffmpeg=ffmpeg_path)
    resolved_ffmpeg = ffmpeg_path or detected.get("ffmpeg_path") or "ffmpeg"
    auto_nvenc = use_nvenc is None
    eff_nvenc = bool(detected.get("nvenc_available")) if auto_nvenc else bool(use_nvenc)

    if dry_run:
        cmd = build_single_track_command(
            image_path=image_path,
            audio_path=audio_path,
            ass_path=ass_path,
            output_path=output_path,
            video_config=cfg,
            ffmpeg_path=resolved_ffmpeg,
            use_nvenc=eff_nvenc,
            pre_scaled=False,
        )
        return {
            "ok": True,
            "dry_run": True,
            "encoder": "h264_nvenc" if eff_nvenc else "libx264",
            "command": cmd,
            "output_path": str(output_path),
        }

    if not detected.get("ffmpeg_found"):
        return {
            "ok": False,
            "dry_run": False,
            "error": "ffmpeg executable not found. Please install ffmpeg or configure custom_ffmpeg.",
            "output_path": str(output_path),
        }

    # Pre-scale static cover once to avoid repeating scale+pad on tens of thousands of frames
    eff_image = str(image_path)
    pre_scaled = False
    if has_image:
        cache_dir = Path(output_path).parent.parent / ".preview_cache"
        cached_png = _prepare_prescaled_cover_png(
            ffmpeg_path=resolved_ffmpeg,
            image_path=eff_image,
            width=int(cfg.width),
            height=int(cfg.height),
            cache_dir=cache_dir,
            fit_mode=getattr(cfg, "fit_mode", "contain"),
        )
        if cached_png is not None:
            eff_image = str(cached_png)
            pre_scaled = True

    fps = int(cfg.fps)
    enc_label = f"{'NVENC' if eff_nvenc else 'x264'} {fps}fps"
    cmd = build_single_track_command(
        image_path=eff_image,
        audio_path=audio_path,
        ass_path=ass_path,
        output_path=output_path,
        video_config=cfg,
        ffmpeg_path=resolved_ffmpeg,
        use_nvenc=eff_nvenc,
        pre_scaled=pre_scaled,
    )
    res = _run_ffmpeg_once(cmd, output_path, timeout_sec, progress_cb, duration_sec, enc_label)
    res["encoder"] = "h264_nvenc" if eff_nvenc else "libx264"
    res["pre_scaled_cover"] = pre_scaled

    # Automatic fallback from NVENC -> libx264 on failure
    if not res.get("ok") and eff_nvenc and auto_nvenc:
        nvenc_err = (res.get("stderr_tail") or res.get("error") or "NVENC failed")[-300:]
        if progress_cb is not None:
            progress_cb(0.0, f"NVENC 失败，自动回退 libx264 {fps}fps 重试...")
        fallback_cmd = build_single_track_command(
            image_path=eff_image,
            audio_path=audio_path,
            ass_path=ass_path,
            output_path=output_path,
            video_config=cfg,
            ffmpeg_path=resolved_ffmpeg,
            use_nvenc=False,
            pre_scaled=pre_scaled,
        )
        fb_res = _run_ffmpeg_once(
            fallback_cmd, output_path, timeout_sec, progress_cb, duration_sec, f"x264 {fps}fps"
        )
        fb_res["encoder"] = "libx264"
        fb_res["pre_scaled_cover"] = pre_scaled
        fb_res["fallback_from_nvenc"] = True
        fb_res["fallback_reason"] = nvenc_err
        return fb_res

    return res


def build_concat_manifest_content(segment_paths: List[str]) -> str:
    """Build ffmpeg concat demuxer file content."""
    lines: List[str] = []
    for seg in segment_paths:
        norm = str(seg).replace("\\", "/").replace("'", r"'\''")
        lines.append(f"file '{norm}'")
    return "\n".join(lines) + ("\n" if lines else "")


def write_concat_manifest(segment_paths: List[str], manifest_path: Path) -> Path:
    """Atomically write ffmpeg concat demuxer manifest."""
    content = build_concat_manifest_content(segment_paths)
    return atomic_write_text(Path(manifest_path), content, encoding="utf-8")


def build_concat_command(
    manifest_path: str,
    output_path: str,
    ffmpeg_path: str = "ffmpeg",
    reencode: bool = False,
) -> List[str]:
    """Build ffmpeg concat demuxer command for merging rendered track MP4s."""
    cmd = [
        ffmpeg_path or "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(manifest_path),
    ]
    if reencode:
        cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k"])
    else:
        cmd.extend(["-c", "copy"])
    cmd.append(str(output_path))
    return cmd


def concat_tracks(
    segment_paths: List[str],
    output_path: str,
    manifest_path: Optional[Path] = None,
    ffmpeg_path: Optional[str] = None,
    reencode: bool = False,
    dry_run: bool = False,
    timeout_sec: int = 3600,
) -> Dict[str, Any]:
    """Create concat manifest (unless dry_run without manifest_path) and run/return concat command."""
    resolved_ffmpeg = ffmpeg_path or detect_media_tools().get("ffmpeg_path") or "ffmpeg"
    out_p = Path(output_path)
    mf_path = Path(manifest_path) if manifest_path else out_p.parent / f"{out_p.stem}_concat.txt"
    manifest_text = build_concat_manifest_content(segment_paths)

    if not dry_run or manifest_path is not None:
        write_concat_manifest(segment_paths, mf_path)

    cmd = build_concat_command(
        manifest_path=str(mf_path),
        output_path=str(out_p),
        ffmpeg_path=resolved_ffmpeg,
        reencode=reencode,
    )
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "manifest_path": str(mf_path),
            "manifest_content": manifest_text,
            "command": cmd,
            "output_path": str(out_p),
        }

    out_p.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
    return {
        "ok": proc.returncode == 0,
        "dry_run": False,
        "returncode": proc.returncode,
        "manifest_path": str(mf_path),
        "command": cmd,
        "output_path": str(out_p),
        "stderr_tail": (proc.stderr or "")[-1200:],
    }
