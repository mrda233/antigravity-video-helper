# -*- coding: utf-8 -*-
"""
Zero-dependency stdio MCP Server for antigravity-video-helper (SEP-1865 MCP App).

Red lines enforced:
  - Strictly 2 public (model-visible) tools: `open_video_studio` and `video_run`.
  - All panel-only tools carry `_meta: {"ui": {"visibility": ["app"]}}`.
  - `open_video_studio` returns a slim (< 1 KB) ready payload for aux_pane persistence.
  - All state/settings/project persistence uses atomic writes (tmp + flush + fsync + os.replace).
"""

from __future__ import annotations

import argparse
import array
import base64
import hashlib
import json
import math
import os
import platform
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(PLUGIN_ROOT_DEFAULT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT_DEFAULT))

from core import __version__, adapters, ass_builder, models, parser, video_muxer  # noqa: E402

def _read_plugin_version(plugin_root: Path = PLUGIN_ROOT_DEFAULT) -> str:
    """Read unified plugin version from plugin.json (fallback '1.0.0')."""
    manifest = plugin_root / "plugin.json"
    if manifest.is_file():
        try:
            raw = json.loads(manifest.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                ver = str(raw.get("version") or "").strip()
                if ver:
                    return ver
        except Exception:
            pass
    return "1.0.0"


APP_VERSION = _read_plugin_version()
APP_URI = "ui://video-studio/app.html"
SERVER_INFO = {"name": "antigravity-video-helper", "version": APP_VERSION}
SUPPORTED_ACTIONS = (
    "check_env",
    "create_project",
    "add_track",
    "import_script",
    "align_anchors",
    "align_qwen",
    "export_ass",
    "render_video",
)
MAX_PREVIEW_IMAGE_BYTES = 4 * 1024 * 1024  # 4 MB
MAX_DROPPED_IMAGE_BYTES = 8 * 1024 * 1024  # 8 MB
MAX_DROPPED_SCRIPT_BYTES = 2 * 1024 * 1024  # 2 MB
AUDIO_EXTS = (".wav", ".mp3", ".flac", ".m4a", ".ogg", ".aac")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
SCRIPT_EXTS = (".md", ".txt")
IMAGE_MIME_MAP = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}
PREVIEW_CHUNK_SIZE = 1572864  # 1.5 MB
PREVIEW_PEAKS_PER_SEC = 20
PREVIEW_PEAKS_MAX_POINTS = 72000
PREVIEW_PCM_SAMPLE_RATE = 8000


def _compute_audio_cache_id(audio_path: Path) -> str:
    st = audio_path.stat()
    raw = f"{str(audio_path.resolve())}|{st.st_size}|{st.st_mtime_ns}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _compute_peaks_u8_from_pcm_s16le(
    pcm_bytes: bytes,
    sample_rate: int = PREVIEW_PCM_SAMPLE_RATE,
    peaks_per_sec: int = PREVIEW_PEAKS_PER_SEC,
    max_points: int = PREVIEW_PEAKS_MAX_POINTS,
) -> bytes:
    n_samples = len(pcm_bytes) // 2
    if n_samples <= 0 or sample_rate <= 0 or peaks_per_sec <= 0:
        return b""
    samples = array.array("h")
    samples.frombytes(pcm_bytes[: n_samples * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    dur_sec = n_samples / float(sample_rate)
    desired = max(1, int(math.ceil(dur_sec * peaks_per_sec)))
    buckets = max(1, min(max_points, desired, n_samples))
    out = bytearray(buckets)
    for i in range(buckets):
        lo = (i * n_samples) // buckets
        hi = ((i + 1) * n_samples) // buckets
        if hi <= lo:
            hi = min(n_samples, lo + 1)
        seg = samples[lo:hi]
        mx = max(abs(min(seg)), abs(max(seg))) if seg else 0
        out[i] = min(255, int(round((mx / 32768.0) * 255.0)))
    return bytes(out)


def _natural_sort_key(path_str: str) -> List[Any]:
    name = Path(path_str).name.lower()
    return [int(tok) if tok.isdigit() else tok for tok in re.split(r"(\d+)", name)]


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _dialog_filetypes(kind: str) -> List[Any]:
    if kind == "audio":
        return [("音频文件", "*.wav *.mp3 *.flac *.m4a *.ogg *.aac"), ("所有文件", "*.*")]
    if kind == "image":
        return [("图片文件", "*.png *.jpg *.jpeg *.webp"), ("所有文件", "*.*")]
    if kind == "script":
        return [("脚本文本", "*.md *.txt"), ("所有文件", "*.*")]
    if kind == "exe":
        return [("可执行文件", "*.exe"), ("所有文件", "*.*")]
    return [("所有文件", "*.*")]


def _run_native_dialog(kind: str, multi: bool = False, initial_dir: str = "") -> List[str]:
    """Open a Windows native file/folder dialog in an isolated subprocess (UTF-8 JSON output)."""
    init_dir = str(initial_dir or "").strip()
    if init_dir and not Path(init_dir).is_dir():
        init_dir = ""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"

    # Primary: tkinter.filedialog with -topmost
    tk_script = (
        "import json, sys, tkinter as tk\n"
        "from tkinter import filedialog\n"
        "kind, multi, init_dir, title, ftypes_json = sys.argv[1], sys.argv[2]=='1', sys.argv[3], sys.argv[4], sys.argv[5]\n"
        "ftypes = [tuple(x) for x in json.loads(ftypes_json)]\n"
        "root = tk.Tk()\n"
        "root.withdraw()\n"
        "try:\n"
        "    root.attributes('-topmost', True)\n"
        "except Exception:\n"
        "    pass\n"
        "kw = {'title': title}\n"
        "if init_dir:\n"
        "    kw['initialdir'] = init_dir\n"
        "if kind == 'dir':\n"
        "    res = filedialog.askdirectory(**kw)\n"
        "    paths = [res] if res else []\n"
        "elif multi:\n"
        "    kw['filetypes'] = ftypes\n"
        "    res = filedialog.askopenfilenames(**kw)\n"
        "    paths = list(res) if res else []\n"
        "else:\n"
        "    kw['filetypes'] = ftypes\n"
        "    res = filedialog.askopenfilename(**kw)\n"
        "    paths = [res] if res else []\n"
        "root.destroy()\n"
        "print(json.dumps(paths, ensure_ascii=False))\n"
    )
    titles = {
        "audio": "选择音频文件（支持多选）" if multi else "选择音频文件",
        "image": "选择封面图片",
        "script": "选择脚本文本 (.md / .txt)",
        "exe": "选择可执行文件 (.exe)",
        "dir": "选择目录",
    }
    title = titles.get(kind, "选择文件")
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                tk_script,
                kind,
                "1" if multi else "0",
                init_dir,
                title,
                json.dumps(_dialog_filetypes(kind), ensure_ascii=False),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=300,
            env=env,
            creationflags=creationflags,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = json.loads(proc.stdout.strip().splitlines()[-1])
            if isinstance(parsed, list):
                return [str(p) for p in parsed if str(p).strip()]
    except Exception:
        pass

    # Fallback on Windows: PowerShell WinForms dialog
    if os.name == "nt":
        ps_filters = {
            "audio": "音频文件 (*.wav;*.mp3;*.flac;*.m4a;*.ogg;*.aac)|*.wav;*.mp3;*.flac;*.m4a;*.ogg;*.aac|所有文件 (*.*)|*.*",
            "image": "图片文件 (*.png;*.jpg;*.jpeg;*.webp)|*.png;*.jpg;*.jpeg;*.webp|所有文件 (*.*)|*.*",
            "script": "脚本文本 (*.md;*.txt)|*.md;*.txt|所有文件 (*.*)|*.*",
            "exe": "可执行文件 (*.exe)|*.exe|所有文件 (*.*)|*.*",
        }
        escaped_dir = init_dir.replace("'", "''")
        escaped_title = title.replace("'", "''")
        if kind == "dir":
            ps_code = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
                f"$d.Description = '{escaped_title}'; "
                + (f"$d.SelectedPath = '{escaped_dir}'; " if escaped_dir else "")
                + "if ($d.ShowDialog() -eq 'OK') { ConvertTo-Json -Compress @($d.SelectedPath) } else { '[]' }"
            )
        else:
            flt = ps_filters.get(kind, "所有文件 (*.*)|*.*").replace("'", "''")
            ps_code = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$d = New-Object System.Windows.Forms.OpenFileDialog; "
                f"$d.Title = '{escaped_title}'; "
                f"$d.Filter = '{flt}'; "
                f"$d.Multiselect = ${'true' if multi else 'false'}; "
                + (f"$d.InitialDirectory = '{escaped_dir}'; " if escaped_dir else "")
                + "if ($d.ShowDialog() -eq 'OK') { ConvertTo-Json -Compress @($d.FileNames) } else { '[]' }"
            )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-STA", "-Command", ps_code],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=300,
                creationflags=creationflags,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                parsed = json.loads(proc.stdout.strip().splitlines()[-1])
                if isinstance(parsed, str):
                    return [parsed] if parsed else []
                if isinstance(parsed, list):
                    return [str(p) for p in parsed if str(p).strip()]
        except Exception:
            pass

    return []


def _send(msg: Dict[str, Any]) -> None:
    line = json.dumps(msg, ensure_ascii=False)
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def probe_qwen_env(
    aligner_python: str = "",
    aligner_model_path: str = "",
) -> Dict[str, Any]:
    """Pure path-check (<10ms) for local Qwen3-ForcedAligner runtime and model."""
    py_path = str(
        aligner_python
        or os.environ.get("QWEN_ALIGN_PYTHON")
        or adapters.DEFAULT_QWEN_ALIGNER_PYTHON
    ).strip()
    model_path = str(
        aligner_model_path
        or os.environ.get("QWEN_ALIGN_MODEL_DIR")
        or adapters.DEFAULT_QWEN_MODEL_PATH
    ).strip()

    python_found = bool(py_path and Path(py_path).is_file())

    model_found = False
    model_dir_exists = False
    if model_path:
        mp = Path(model_path)
        model_dir_exists = mp.exists()
        if mp.is_dir():
            has_config = (mp / "config.json").is_file()
            has_weights = (
                (mp / "model.safetensors").is_file()
                or (mp / "pytorch_model.bin").is_file()
                or any(mp.glob("*.safetensors"))
                or any(mp.glob("*.bin"))
            )
            model_found = bool(has_config or has_weights)

    ready = bool(python_found and model_found)
    missing_parts: List[str] = []
    if not python_found:
        missing_parts.append(f"缺少 Python 环境（{py_path or '未配置'}）")
    if not model_found:
        if not model_path or not model_dir_exists:
            missing_parts.append(f"缺少模型目录（{model_path or '未配置'}）")
        elif not Path(model_path).is_dir():
            missing_parts.append(f"模型路径不是目录（{model_path}）")
        else:
            missing_parts.append(f"模型目录缺少 config.json 或权重文件（{model_path}）")

    return {
        "ready": ready,
        "python_found": python_found,
        "python_path": py_path,
        "model_found": model_found,
        "model_path": model_path,
        "reason": "" if ready else "；".join(missing_parts),
    }


def _ok_json(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "structuredContent": payload,
    }


def _err(message: str) -> Dict[str, Any]:
    return {
        "isError": True,
        "content": [{"type": "text", "text": message}],
    }


class VideoStudioServer:
    def __init__(self, plugin_root: Path, data_dir: Path) -> None:
        self.plugin_root = Path(plugin_root).resolve()
        self.data_dir = Path(data_dir).resolve()
        self.index_path = self.data_dir / "projects_index.json"
        self.settings_path = self.data_dir / "settings.json"
        self._ai_job_lock = threading.Lock()
        self._active_ai_job_id: Optional[str] = None
        self._ai_jobs: Dict[str, Dict[str, Any]] = {}

    @staticmethod
    def _prune_unused_speaker_styles(project: models.Project) -> int:
        used_speakers = {
            c.speaker.strip()
            for t in project.tracks
            for c in t.cues
            if c.cue_type == "dialogue" and c.speaker and c.speaker.strip()
        }
        stale = [name for name in list(project.speaker_styles.keys()) if name not in used_speakers]
        for name in stale:
            del project.speaker_styles[name]
        return len(stale)

    def _update_ai_job(self, job_id: str, **fields: Any) -> None:
        with self._ai_job_lock:
            job = self._ai_jobs.get(job_id)
            if job is not None:
                job.update(fields)

    def _try_start_ai_job(
        self,
        kind: str,
        label: str,
        project_id: str,
        track_id: str,
        runner: Callable[[Callable[[Dict[str, Any]], None]], Dict[str, Any]],
    ) -> Dict[str, Any]:
        with self._ai_job_lock:
            active_id = self._active_ai_job_id
            if active_id:
                active = self._ai_jobs.get(active_id)
                if active and active.get("status") == "running":
                    active_label = active.get("label") or active.get("kind") or "任务"
                    return _err(f"本地模型正在执行「{active_label}」，请等待完成后再启动新任务")
            job_id = f"job_{uuid.uuid4().hex[:10]}"
            now_mono = time.monotonic()
            self._active_ai_job_id = job_id
            self._ai_jobs[job_id] = {
                "job_id": job_id,
                "kind": kind,
                "label": label,
                "project_id": project_id,
                "track_id": track_id,
                "status": "running",
                "percent": 0,
                "indeterminate": True,
                "done": 0,
                "total": 0,
                "message": f"正在启动 {label}...",
                "started_at": now_mono,
                "elapsed_sec": 0.0,
                "project": None,
                "stats": None,
                "error": "",
            }

        def _progress_cb(p: Dict[str, Any]) -> None:
            with self._ai_job_lock:
                job = self._ai_jobs.get(job_id)
                if job is None:
                    return
                if "percent" in p:
                    job["percent"] = max(0, min(100, int(p["percent"])))
                if "indeterminate" in p:
                    job["indeterminate"] = bool(p["indeterminate"])
                if "done" in p:
                    job["done"] = int(p["done"])
                if "total" in p:
                    job["total"] = int(p["total"])
                if "message" in p and p["message"]:
                    job["message"] = str(p["message"])
                job["elapsed_sec"] = round(max(0.0, time.monotonic() - job["started_at"]), 2)

        def _worker_thread() -> None:
            try:
                outcome = runner(_progress_cb) or {}
                with self._ai_job_lock:
                    job = self._ai_jobs.get(job_id)
                    if job is not None:
                        job["status"] = "done"
                        job["percent"] = 100
                        job["indeterminate"] = False
                        job["message"] = str(outcome.get("message") or f"{label}完成")
                        job["elapsed_sec"] = round(max(0.0, time.monotonic() - job["started_at"]), 2)
                        job["project"] = outcome.get("project")
                        job["stats"] = outcome.get("stats")
                        job["error"] = ""
                    if self._active_ai_job_id == job_id:
                        self._active_ai_job_id = None
            except Exception as exc:
                with self._ai_job_lock:
                    job = self._ai_jobs.get(job_id)
                    if job is not None:
                        job["status"] = "error"
                        job["indeterminate"] = False
                        job["error"] = str(exc)
                        job["message"] = str(exc)
                        job["elapsed_sec"] = round(max(0.0, time.monotonic() - job["started_at"]), 2)
                    if self._active_ai_job_id == job_id:
                        self._active_ai_job_id = None

        th = threading.Thread(target=_worker_thread, name=f"ai-job-{job_id}", daemon=True)
        th.start()

        return _ok_json(
            {
                "ok": True,
                "job_id": job_id,
                "kind": kind,
                "label": label,
                "status": "running",
                "percent": 0,
                "indeterminate": True,
                "message": f"正在启动 {label}...",
            }
        )

    def _get_html_path(self) -> Path:
        override = os.environ.get("VIDEO_STUDIO_APP_HTML", "").strip()
        if override:
            p = Path(override)
            if p.is_file():
                return p
        return self.plugin_root / "ui" / "video_app.html"

    # ---- Persistence helpers (atomic writes) ----

    def _load_settings(self) -> Dict[str, Any]:
        default: Dict[str, Any] = {
            "custom_ffmpeg": "",
            "last_output_dir": "",
            "last_audio_dir": "",
            "last_image_dir": "",
            "last_script_dir": "",
            "aligner_python": "",
            "aligner_model_path": "",
        }
        result = dict(default)
        if self.settings_path.is_file():
            try:
                raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    result = {k: str(raw.get(k) or "").strip() for k in default}
            except Exception:
                pass
        # Auto-detect default Qwen3 aligner paths if not configured yet
        if not result["aligner_python"] and Path(adapters.DEFAULT_QWEN_ALIGNER_PYTHON).is_file():
            result["aligner_python"] = adapters.DEFAULT_QWEN_ALIGNER_PYTHON
        if not result["aligner_model_path"] and Path(adapters.DEFAULT_QWEN_MODEL_PATH).exists():
            result["aligner_model_path"] = adapters.DEFAULT_QWEN_MODEL_PATH
        return result

    def _save_settings(self, settings: Dict[str, Any]) -> Dict[str, Any]:
        current = self._load_settings()
        keys = (
            "custom_ffmpeg",
            "last_output_dir",
            "last_audio_dir",
            "last_image_dir",
            "last_script_dir",
            "aligner_python",
            "aligner_model_path",
        )
        clean = {k: str(settings.get(k, current.get(k, "")) or "").strip() for k in keys}
        self.data_dir.mkdir(parents=True, exist_ok=True)
        models.atomic_write_json(self.settings_path, clean)
        return self._load_settings()

    def _load_index(self) -> Dict[str, Any]:
        default: Dict[str, Any] = {"active_project_id": "", "projects": []}
        if not self.index_path.is_file():
            return default
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {
                    "active_project_id": str(raw.get("active_project_id") or ""),
                    "projects": [p for p in (raw.get("projects") or []) if isinstance(p, dict)],
                }
        except Exception:
            pass
        return default

    def _save_index(self, idx: Dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        models.atomic_write_json(self.index_path, idx)

    def _record_project(self, project: models.Project, project_path: Path) -> None:
        idx = self._load_index()
        entry = {
            "project_id": project.project_id,
            "title": project.title,
            "project_path": str(project_path.resolve()),
            "output_dir": project.output_dir,
        }
        items = [p for p in idx["projects"] if p.get("project_id") != project.project_id]
        items.insert(0, entry)
        idx["active_project_id"] = project.project_id
        idx["projects"] = items[:32]
        self._save_index(idx)

    def _resolve_project_path(self, args: Dict[str, Any]) -> Path:
        raw = str(args.get("project_path") or "").strip()
        if raw:
            p = Path(raw).expanduser()
            if p.is_dir():
                return (p / "project.json").resolve()
            return p.resolve()
        idx = self._load_index()
        proj_id = str(args.get("project_id") or idx.get("active_project_id") or "").strip()
        if proj_id:
            for item in idx["projects"]:
                if item.get("project_id") == proj_id and item.get("project_path"):
                    return Path(item["project_path"]).resolve()
        raise ValueError("Missing 'project_path' (or registered 'project_id').")

    def _effective_ffmpeg(self, override: Optional[str] = None) -> Optional[str]:
        val = str(override or "").strip()
        if val:
            return val
        saved = self._load_settings().get("custom_ffmpeg", "").strip()
        return saved or None

    def _build_env_info(self, custom_ffmpeg: Optional[str] = None) -> Dict[str, Any]:
        settings = self._load_settings()
        eff = self._effective_ffmpeg(custom_ffmpeg)
        media = video_muxer.detect_media_tools(custom_ffmpeg=eff)
        qwen_aligner = adapters.QwenForcedAligner(
            aligner_python=settings.get("aligner_python", ""),
            model_path=settings.get("aligner_model_path", ""),
            ffmpeg_path=media.get("ffmpeg_path"),
            ffprobe_path=media.get("ffprobe_path"),
        )
        qwen_caps = qwen_aligner.capabilities()
        qwen_probe = probe_qwen_env(
            aligner_python=settings.get("aligner_python", ""),
            aligner_model_path=settings.get("aligner_model_path", ""),
        )
        return {
            "version": APP_VERSION,
            "os": platform.platform(),
            "python": platform.python_version(),
            "custom_ffmpeg": settings.get("custom_ffmpeg", ""),
            "aligner_python": settings.get("aligner_python", ""),
            "aligner_model_path": settings.get("aligner_model_path", ""),
            "qwen_aligner_ready": bool(qwen_caps.get("ready")),
            "qwen_aligner": qwen_caps,
            "qwen": qwen_probe,
            "media_tools": media,
            "adapters": {
                "transcribers": [
                    adapters.InternalAgentTranscriber().capabilities(),
                    adapters.ExternalApiTranscriber().capabilities(),
                ],
                "aligners": [
                    adapters.AnchorInterpolateAligner().capabilities(),
                    qwen_caps,
                ],
            },
        }

    def _build_app_state(self, project_id: Optional[str] = None) -> Dict[str, Any]:
        idx = self._load_index()
        target_id = str(project_id or idx.get("active_project_id") or "").strip()
        active_project: Optional[Dict[str, Any]] = None
        active_project_path = ""

        # Filter to keep index list accurate while surfacing existence status
        projects_out: List[Dict[str, Any]] = []
        for item in idx["projects"]:
            pp = str(item.get("project_path") or "")
            exists = bool(pp and Path(pp).is_file())
            projects_out.append({**item, "exists": exists})

        if not target_id and projects_out:
            for item in projects_out:
                if item["exists"]:
                    target_id = item["project_id"]
                    break

        if target_id:
            for item in projects_out:
                if item.get("project_id") == target_id and item["exists"]:
                    try:
                        proj = models.load_project(Path(item["project_path"]))
                        active_project = proj.to_dict()
                        active_project_path = item["project_path"]
                    except Exception:
                        active_project = None
                    break

        env_info = self._build_env_info()
        return {
            "ok": True,
            "version": APP_VERSION,
            "env": env_info,
            "qwen_aligner_ready": bool(env_info.get("qwen_aligner_ready")),
            "settings": self._load_settings(),
            "active_project_id": target_id if active_project else "",
            "active_project_path": active_project_path,
            "projects": projects_out,
            "active_project": active_project,
        }

    # ---- Public Tool 1: open_video_studio (slim < 1 KB payload) ----

    def tool_open_video_studio(self, args: Dict[str, Any]) -> Dict[str, Any]:
        idx = self._load_index()
        payload = {
            "ok": True,
            "ready": True,
            "version": APP_VERSION,
            "projects_count": len(idx["projects"]),
            "active_project_id": str(args.get("project_id") or idx.get("active_project_id") or ""),
        }
        return _ok_json(payload)

    # ---- Public Tool 2: video_run (unified action router) ----

    def tool_video_run(self, args: Dict[str, Any]) -> Dict[str, Any]:
        action = str(args.get("action") or "").strip()
        if action not in SUPPORTED_ACTIONS:
            return _err(f"Unsupported action {action!r}. Expected one of: {', '.join(SUPPORTED_ACTIONS)}.")

        if action == "check_env":
            return self._act_check_env(args)
        if action == "create_project":
            return self._act_create_project(args)
        if action == "add_track":
            return self._act_add_track(args)
        if action == "import_script":
            return self._act_import_script(args)
        if action == "align_anchors":
            return self._act_align_anchors(args)
        if action == "align_qwen":
            return self._act_align_qwen(args)
        if action == "export_ass":
            return self._act_export_ass(args)
        if action == "render_video":
            return self._act_render_video(args)
        return _err(f"Unhandled action: {action}")

    def _act_check_env(self, args: Dict[str, Any]) -> Dict[str, Any]:
        info = self._build_env_info(custom_ffmpeg=args.get("custom_ffmpeg"))
        return _ok_json({"ok": True, **info})

    def _act_create_project(self, args: Dict[str, Any]) -> Dict[str, Any]:
        title = str(args.get("title") or "").strip()
        output_dir = str(args.get("output_dir") or "").strip()
        if not title:
            return _err("create_project requires 'title'.")
        if not output_dir:
            return _err("create_project requires 'output_dir'.")

        out_dir_path = Path(output_dir).expanduser().resolve()
        out_dir_path.mkdir(parents=True, exist_ok=True)
        proj_path = (
            Path(str(args["project_path"])).expanduser().resolve()
            if args.get("project_path")
            else (out_dir_path / "project.json")
        )

        project = models.new_project(
            title=title,
            output_dir=str(out_dir_path),
            project_id=str(args.get("project_id") or "").strip() or None,
        )
        if isinstance(args.get("video_config"), dict):
            project.video_config = models.VideoConfig.from_dict(args["video_config"])

        models.save_project(project, proj_path)
        self._record_project(project, proj_path)

        return _ok_json(
            {
                "ok": True,
                "project_id": project.project_id,
                "title": project.title,
                "project_path": str(proj_path),
                "output_dir": str(out_dir_path),
            }
        )

    def _act_add_track(self, args: Dict[str, Any]) -> Dict[str, Any]:
        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)

        title = str(args.get("title") or "").strip()
        if not title:
            return _err("add_track requires 'title'.")

        track_id = str(args.get("track_id") or f"trk_{uuid.uuid4().hex[:8]}").strip()
        if project.get_track(track_id) is not None:
            return _err(f"Track already exists: {track_id}")

        order = int(args["order"]) if args.get("order") is not None else len(project.tracks)
        audio_path = str(args.get("audio_path") or "").strip()
        duration_sec = args.get("duration_sec")
        if duration_sec is not None:
            duration_sec = float(duration_sec)
        elif audio_path:
            duration_sec = adapters.probe_audio_duration(audio_path)

        track = models.Track(
            track_id=track_id,
            order=order,
            title=title,
            subtitle=str(args.get("subtitle") or "").strip(),
            audio_path=audio_path,
            duration_sec=duration_sec,
            cover_image_path=str(args.get("cover_image_path") or "").strip(),
            script_path=str(args.get("script_path") or "").strip(),
            status="pending",
        )
        project.tracks.append(track)
        project.tracks.sort(key=lambda t: t.order)
        models.save_project(project, proj_path)

        return _ok_json(
            {
                "ok": True,
                "project_path": str(proj_path),
                "track": {
                    "track_id": track.track_id,
                    "order": track.order,
                    "title": track.title,
                    "duration_sec": track.duration_sec,
                    "status": track.status,
                },
                "total_tracks": len(project.tracks),
            }
        )

    def _act_import_script(self, args: Dict[str, Any]) -> Dict[str, Any]:
        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)

        track_id = str(args.get("track_id") or "").strip()
        track = project.get_track(track_id)
        if track is None:
            return _err(f"Track not found: {track_id!r}")

        script_path = str(args.get("script_path") or track.script_path or "").strip()
        script_text = args.get("script_text")
        force_format = args.get("force_format")

        if script_text is not None and str(script_text).strip():
            parsed = parser.parse_script_text(
                str(script_text),
                existing_styles=project.speaker_styles,
                force_format=force_format,
            )
        elif script_path:
            p = Path(script_path).expanduser().resolve()
            if not p.is_file():
                return _err(f"Script file not found: {p}")
            track.script_path = str(p)
            parsed = parser.parse_script_file(
                p,
                existing_styles=project.speaker_styles,
                force_format=force_format,
            )
        else:
            return _err("import_script requires 'script_path' or 'script_text'.")

        track.cues = parsed.cues
        track.status = "parsed"
        project.speaker_styles = parsed.speaker_styles
        self._prune_unused_speaker_styles(project)
        models.save_project(project, proj_path)

        return _ok_json(
            {
                "ok": True,
                "project_path": str(proj_path),
                "track_id": track.track_id,
                "stats": parsed.stats,
                "speakers": parsed.speakers,
            }
        )

    def _act_align_anchors(self, args: Dict[str, Any]) -> Dict[str, Any]:
        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)

        track_id = str(args.get("track_id") or "").strip()
        track = project.get_track(track_id)
        if track is None:
            return _err(f"Track not found: {track_id!r}")

        aligner = adapters.AnchorInterpolateAligner(
            min_duration=float(args.get("min_duration", 0.8)),
            max_duration=float(args.get("max_duration", 8.0)),
            gap_sec=float(args.get("gap_sec", 0.05)),
        )
        duration_sec = args.get("duration_sec")
        effective_dur = float(duration_sec) if duration_sec is not None else track.duration_sec

        aligned_cues = aligner.align(
            audio_path=track.audio_path or None,
            cues=track.cues,
            duration_sec=effective_dur,
        )
        track.cues = aligned_cues
        if effective_dur is not None:
            track.duration_sec = effective_dur
        track.status = "aligned"
        models.save_project(project, proj_path)

        timeline = [c for c in aligned_cues if c.cue_type != "heading"]
        return _ok_json(
            {
                "ok": True,
                "project_path": str(proj_path),
                "track_id": track.track_id,
                "aligned_count": len(timeline),
                "first_start_sec": timeline[0].start_sec if timeline else None,
                "last_end_sec": timeline[-1].end_sec if timeline else None,
            }
        )

    def _act_align_qwen(self, args: Dict[str, Any]) -> Dict[str, Any]:
        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)

        track_id = str(args.get("track_id") or "").strip()
        track = project.get_track(track_id)
        if track is None:
            return _err(f"Track not found: {track_id!r}")

        settings = self._load_settings()
        eff_ffmpeg = self._effective_ffmpeg(args.get("custom_ffmpeg"))
        media = video_muxer.detect_media_tools(custom_ffmpeg=eff_ffmpeg)

        aligner_py = str(args.get("aligner_python") or settings.get("aligner_python") or "").strip()
        model_path = str(args.get("aligner_model_path") or settings.get("aligner_model_path") or "").strip()
        language = str(args.get("language") or "Japanese").strip() or "Japanese"

        aligner = adapters.QwenForcedAligner(
            aligner_python=aligner_py,
            model_path=model_path,
            ffmpeg_path=media.get("ffmpeg_path"),
            ffprobe_path=media.get("ffprobe_path"),
        )
        duration_sec = args.get("duration_sec")
        effective_dur = float(duration_sec) if duration_sec is not None else track.duration_sec

        aligned_cues = aligner.align(
            audio_path=track.audio_path or None,
            cues=track.cues,
            duration_sec=effective_dur,
            language=language,
        )
        track.cues = aligned_cues
        if aligner.last_run_info.get("duration_sec"):
            track.duration_sec = float(aligner.last_run_info["duration_sec"])
        elif effective_dur is not None:
            track.duration_sec = effective_dur
        track.status = "aligned"
        models.save_project(project, proj_path)

        timeline = [c for c in aligned_cues if c.cue_type != "heading"]
        info = aligner.last_run_info
        return _ok_json(
            {
                "ok": True,
                "project_path": str(proj_path),
                "track_id": track.track_id,
                "device": info.get("device", "unknown"),
                "elapsed_sec": info.get("elapsed_sec", 0.0),
                "segment_count": info.get("segment_count", 1),
                "aligned_count": info.get("aligned_count", len(timeline)),
                "skipped_count": info.get("skipped_count", 0),
                "total_timeline_cues": len(timeline),
                "first_start_sec": timeline[0].start_sec if timeline else None,
                "last_end_sec": timeline[-1].end_sec if timeline else None,
            }
        )

    def _act_export_ass(self, args: Dict[str, Any]) -> Dict[str, Any]:
        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)

        track_id = str(args.get("track_id") or "").strip()
        track = project.get_track(track_id)
        if track is None:
            return _err(f"Track not found: {track_id!r}")

        out_raw = str(args.get("output_path") or "").strip()
        if out_raw:
            out_path = Path(out_raw).expanduser().resolve()
        else:
            out_path = Path(project.output_dir) / "subtitles" / f"{track.order:02d}_{track.track_id}.ass"

        written = ass_builder.export_track_ass(
            track=track,
            project=project,
            output_path=out_path,
            bilingual=args.get("bilingual"),
            show_track_heading=args.get("show_track_heading"),
            include_section_headings=bool(args.get("include_section_headings", False)),
            show_speaker_prefix=bool(args.get("show_speaker_prefix", False)),
        )
        models.save_project(project, proj_path)

        return _ok_json(
            {
                "ok": True,
                "track_id": track.track_id,
                "ass_path": str(written),
                "bytes": written.stat().st_size,
            }
        )

    def _act_render_video(
        self,
        args: Dict[str, Any],
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)

        dry_run = bool(args.get("dry_run", False))
        custom_ffmpeg = self._effective_ffmpeg(args.get("custom_ffmpeg"))
        track_id = str(args.get("track_id") or "").strip()
        out_dir = Path(project.output_dir)

        if track_id:
            track = project.get_track(track_id)
            if track is None:
                return _err(f"Track not found: {track_id!r}")
            explicit_ass = str(args.get("ass_path") or "").strip()
            if explicit_ass:
                ass_path = Path(explicit_ass)
            else:
                ass_path = out_dir / "subtitles" / f"{track.order:02d}_{track.track_id}.ass"
                # Always refresh .ass from latest cues & speaker_styles before rendering
                ass_builder.export_track_ass(track=track, project=project, output_path=ass_path)
            out_mp4 = Path(
                str(args.get("output_path") or (out_dir / "segments" / f"{track.order:02d}_{track.track_id}.mp4"))
            )
            trk_dur = track.duration_sec
            if (not trk_dur or trk_dur <= 0) and track.audio_path and not dry_run:
                trk_dur = adapters.probe_audio_duration(track.audio_path)

            def _single_pcb(pct: float, msg: str) -> None:
                if progress_cb is not None:
                    progress_cb(
                        {
                            "percent": int(round(pct)),
                            "indeterminate": not bool(trk_dur and trk_dur > 0),
                            "done": 0,
                            "total": 1,
                            "message": msg,
                        }
                    )

            res = video_muxer.render_single_track(
                image_path=track.cover_image_path,
                audio_path=track.audio_path,
                ass_path=str(ass_path),
                output_path=str(out_mp4),
                video_config=project.video_config,
                ffmpeg_path=custom_ffmpeg,
                dry_run=dry_run,
                progress_cb=_single_pcb if (progress_cb is not None and not dry_run) else None,
                duration_sec=trk_dur,
            )
            if res.get("ok") and not dry_run:
                track.status = "rendered"
                models.save_project(project, proj_path)
            return _ok_json(
                {
                    "ok": bool(res.get("ok")),
                    "mode": "single_track",
                    "track_id": track.track_id,
                    "ass_path": str(ass_path),
                    **res,
                }
            )

        # Multi-track full episode render + concat
        if not project.tracks:
            return _err("Project has no tracks to render.")

        seg_results: List[Dict[str, Any]] = []
        seg_paths: List[str] = []
        ordered_tracks = sorted(project.tracks, key=lambda t: t.order)
        total_tracks = len(ordered_tracks)
        for t_idx, track in enumerate(ordered_tracks):
            ass_path = out_dir / "subtitles" / f"{track.order:02d}_{track.track_id}.ass"
            # Always refresh .ass from latest cues & speaker_styles before rendering
            ass_builder.export_track_ass(track=track, project=project, output_path=ass_path)
            seg_mp4 = out_dir / "segments" / f"{track.order:02d}_{track.track_id}.mp4"
            trk_dur = track.duration_sec
            if (not trk_dur or trk_dur <= 0) and track.audio_path and not dry_run:
                trk_dur = adapters.probe_audio_duration(track.audio_path)

            def _multi_pcb(pct: float, msg: str, _i: int = t_idx, _title: str = track.title) -> None:
                if progress_cb is not None:
                    overall = int(round(((_i + pct / 100.0) / max(1, total_tracks)) * 95.0))
                    progress_cb(
                        {
                            "percent": max(0, min(95, overall)),
                            "indeterminate": False,
                            "done": _i,
                            "total": total_tracks,
                            "message": f"[{_i + 1}/{total_tracks} {_title}] {msg}",
                        }
                    )

            res = video_muxer.render_single_track(
                image_path=track.cover_image_path,
                audio_path=track.audio_path,
                ass_path=str(ass_path),
                output_path=str(seg_mp4),
                video_config=project.video_config,
                ffmpeg_path=custom_ffmpeg,
                dry_run=dry_run,
                progress_cb=_multi_pcb if (progress_cb is not None and not dry_run) else None,
                duration_sec=trk_dur,
            )
            seg_results.append({"track_id": track.track_id, "ass_path": str(ass_path), **res})
            seg_paths.append(str(seg_mp4))
            if not res.get("ok"):
                return _ok_json({"ok": False, "mode": "multi_track", "segments": seg_results, "error": res.get("error", "Segment render failed")})

        if progress_cb is not None and not dry_run:
            progress_cb(
                {
                    "percent": 96,
                    "indeterminate": True,
                    "done": total_tracks,
                    "total": total_tracks,
                    "message": "正在拼接整期 MP4...",
                }
            )
        final_mp4 = Path(str(args.get("output_path") or (out_dir / f"{project.project_id}_full.mp4")))
        concat_res = video_muxer.concat_tracks(
            segment_paths=seg_paths,
            output_path=str(final_mp4),
            ffmpeg_path=custom_ffmpeg,
            reencode=bool(args.get("reencode", False)),
            dry_run=dry_run,
        )
        if concat_res.get("ok") and not dry_run:
            for track in ordered_tracks:
                track.status = "rendered"
            models.save_project(project, proj_path)

        return _ok_json(
            {
                "ok": bool(concat_res.get("ok")),
                "mode": "multi_track",
                "output_path": str(final_mp4),
                "segments": seg_results,
                "concat": concat_res,
            }
        )

    # ---- Private App-Only Tools (_meta.ui.visibility = ["app"]) ----

    def tool_app_get_state(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return _ok_json(self._build_app_state(project_id=args.get("project_id")))

    def tool_app_save_settings(self, args: Dict[str, Any]) -> Dict[str, Any]:
        patch: Dict[str, Any] = {}
        for k in (
            "custom_ffmpeg",
            "last_output_dir",
            "last_audio_dir",
            "last_image_dir",
            "last_script_dir",
            "aligner_python",
            "aligner_model_path",
        ):
            if k in args:
                patch[k] = args.get(k, "")
        saved = self._save_settings(patch)
        env_info = self._build_env_info()
        return _ok_json(
            {
                "ok": True,
                "settings": saved,
                "env": env_info,
                "qwen_aligner_ready": bool(env_info.get("qwen_aligner_ready")),
            }
        )

    def tool_app_import_audio_paths(self, args: Dict[str, Any]) -> Dict[str, Any]:
        raw_paths = args.get("audio_paths")
        if not isinstance(raw_paths, list) or not raw_paths:
            return _err("audio_paths 必须是非空路径列表。")
        clean_paths = sorted(
            [str(p).strip() for p in raw_paths if str(p or "").strip()],
            key=_natural_sort_key,
        )
        if not clean_paths:
            return _err("未提供有效的音频文件路径。")

        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)

        added_ids: List[str] = []
        for ap in clean_paths:
            p = Path(ap)
            dur_val = adapters.probe_audio_duration(ap) if p.is_file() else None
            trk = models.Track(
                track_id=f"trk_{uuid.uuid4().hex[:8]}",
                order=len(project.tracks),
                title=p.stem or f"片段 {len(project.tracks) + 1}",
                audio_path=ap,
                duration_sec=dur_val,
                status="pending",
            )
            project.tracks.append(trk)
            added_ids.append(trk.track_id)

        project.tracks.sort(key=lambda t: t.order)
        for i, t in enumerate(project.tracks):
            t.order = i
        models.save_project(project, proj_path)

        first_parent = Path(clean_paths[0]).parent
        settings = (
            self._save_settings({"last_audio_dir": str(first_parent)})
            if first_parent.is_dir()
            else self._load_settings()
        )
        return _ok_json(
            {
                "ok": True,
                "cancelled": False,
                "added_count": len(added_ids),
                "added_track_ids": added_ids,
                "project": project.to_dict(),
                "settings": settings,
            }
        )

    def tool_app_pick_and_import_audio(self, args: Dict[str, Any]) -> Dict[str, Any]:
        settings = self._load_settings()
        init_dir = str(args.get("initial_dir") or settings.get("last_audio_dir") or "").strip()
        picked = _run_native_dialog(kind="audio", multi=True, initial_dir=init_dir)
        if not picked:
            return _ok_json({"ok": True, "cancelled": True, "added_count": 0, "added_track_ids": []})
        return self.tool_app_import_audio_paths({**args, "audio_paths": picked})

    def tool_app_pick_file(self, args: Dict[str, Any]) -> Dict[str, Any]:
        kind = str(args.get("kind") or "").strip().lower()
        if kind not in ("image", "script", "audio", "dir", "exe"):
            return _err(f"不支持的 kind: {kind!r}（仅支持 image/script/audio/dir/exe）")
        settings = self._load_settings()
        dir_key_map = {
            "image": "last_image_dir",
            "script": "last_script_dir",
            "audio": "last_audio_dir",
            "dir": "last_output_dir",
        }
        dir_key = dir_key_map.get(kind, "")
        init_dir = str(args.get("initial_dir") or (settings.get(dir_key) if dir_key else "") or "").strip()
        if init_dir and Path(init_dir).is_file():
            init_dir = str(Path(init_dir).parent)
        picked_list = _run_native_dialog(kind=kind, multi=False, initial_dir=init_dir)
        if not picked_list:
            return _ok_json({"ok": True, "cancelled": True, "path": "", "settings": settings})
        picked = picked_list[0]
        remember_dir = picked if kind == "dir" else str(Path(picked).parent)
        if dir_key and remember_dir and Path(remember_dir).is_dir():
            settings = self._save_settings({dir_key: remember_dir})
        return _ok_json({"ok": True, "cancelled": False, "path": picked, "settings": settings})

    def _maybe_auto_resize_canvas(self, project: models.Project, image_path: str) -> None:
        if getattr(project.video_config, "canvas_mode", "auto") != "auto":
            return
        img_p = str(image_path or "").strip()
        if not img_p or not Path(img_p).is_file():
            return
        tools = video_muxer.detect_media_tools(custom_ffmpeg=self._effective_ffmpeg())
        ffprobe = tools.get("ffprobe_path") or "ffprobe"
        size = video_muxer.probe_image_size(img_p, ffprobe_path=ffprobe)
        if size:
            w, h = video_muxer.compute_auto_canvas_size(size[0], size[1])
            project.video_config.width = w
            project.video_config.height = h

    def tool_app_save_dropped_asset(self, args: Dict[str, Any]) -> Dict[str, Any]:
        kind = str(args.get("kind") or "").strip().lower()
        raw_name = str(args.get("filename") or "").strip()
        safe_name = Path(raw_name).name if raw_name else ""
        if not safe_name:
            return _err("缺少有效的 filename。")
        ext = Path(safe_name).suffix.lower()
        if ext in AUDIO_EXTS:
            return _err("严禁通过 app_save_dropped_asset 传输大体积音频文件，请使用原生多选框或本地路径。")

        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)
        out_dir = Path(project.output_dir) if project.output_dir else proj_path.parent

        if kind == "image":
            if ext not in IMAGE_EXTS:
                return _err(f"不支持的图片格式: {ext!r}")
            b64 = str(args.get("content_base64") or "").strip()
            if not b64:
                return _err("缺少图片 content_base64 内容。")
            if "," in b64 and b64.lower().startswith("data:"):
                b64 = b64.split(",", 1)[1]
            try:
                raw_bytes = base64.b64decode(b64, validate=False)
            except Exception as exc:
                return _err(f"图片 Base64 解码失败: {exc}")
            if len(raw_bytes) > MAX_DROPPED_IMAGE_BYTES:
                mb = len(raw_bytes) / (1024 * 1024)
                return _err(f"封面图体积超过上限 ({mb:.2f} MB > 8 MB)，请改用本地路径选择。")
            dest = (out_dir / "assets" / safe_name).resolve()
            _atomic_write_bytes(dest, raw_bytes)
        elif kind == "script":
            if ext not in SCRIPT_EXTS:
                return _err(f"不支持的脚本格式: {ext!r}")
            text = args.get("content_text")
            if text is not None:
                raw_bytes = str(text).encode("utf-8")
            else:
                b64 = str(args.get("content_base64") or "").strip()
                if not b64:
                    return _err("缺少脚本 content_text 或 content_base64 内容。")
                raw_bytes = base64.b64decode(b64, validate=False)
            if len(raw_bytes) > MAX_DROPPED_SCRIPT_BYTES:
                mb = len(raw_bytes) / (1024 * 1024)
                return _err(f"脚本文本超过上限 ({mb:.2f} MB > 2 MB)，请改用本地路径导入。")
            dest = (out_dir / "scripts" / safe_name).resolve()
            _atomic_write_bytes(dest, raw_bytes)
        else:
            return _err(f"不支持的 kind: {kind!r}（仅支持 image/script）")

        track_id = str(args.get("track_id") or "").strip()
        bound = False
        if track_id:
            trk = project.get_track(track_id)
            if trk is not None:
                if kind == "image":
                    trk.cover_image_path = str(dest)
                    self._maybe_auto_resize_canvas(project, str(dest))
                else:
                    trk.script_path = str(dest)
                models.save_project(project, proj_path)
                bound = True

        return _ok_json(
            {
                "ok": True,
                "kind": kind,
                "path": str(dest),
                "size_bytes": len(raw_bytes),
                "bound_track_id": track_id if bound else "",
                "project": project.to_dict(),
            }
        )

    def tool_app_prepare_audio_preview(self, args: Dict[str, Any]) -> Dict[str, Any]:
        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)
        track_id = str(args.get("track_id") or "").strip()
        trk = project.get_track(track_id)
        if trk is None:
            return _err(f"未找到片段: {track_id!r}")
        if not trk.audio_path:
            return _err("该片段尚未绑定音频文件。")
        ap = Path(trk.audio_path)
        if not ap.is_file():
            return _err(f"音频文件不存在: {ap}")

        out_dir = Path(project.output_dir) if project.output_dir else proj_path.parent
        cache_dir = out_dir / ".preview_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_id = _compute_audio_cache_id(ap)
        proxy_mp3 = cache_dir / f"{cache_id}_v2.mp3"
        peaks_path = cache_dir / f"{cache_id}.peaks_v2.json"

        was_cached = proxy_mp3.is_file() and proxy_mp3.stat().st_size > 0
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        ffmpeg_bin = ""
        if not was_cached or not peaks_path.is_file():
            eff_ffmpeg = self._effective_ffmpeg(args.get("custom_ffmpeg"))
            tools = video_muxer.detect_media_tools(custom_ffmpeg=eff_ffmpeg)
            ffmpeg_bin = tools.get("ffmpeg_path") or ""

        if not was_cached:
            if not ffmpeg_bin:
                return _err("未检测到 ffmpeg，无法生成低码率预览代理音频。请在右上角环境设置中配置 ffmpeg 路径。")
            tmp_mp3 = cache_dir / f".{cache_id}.{uuid.uuid4().hex[:8]}.mp3.tmp"
            cmd = [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(ap),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "44100",
                "-b:a",
                "48k",
                "-write_xing",
                "1",
                "-f",
                "mp3",
                str(tmp_mp3),
            ]
            try:
                proc = subprocess.run(cmd, capture_output=True, timeout=180, creationflags=creationflags)
                if proc.returncode != 0 or not tmp_mp3.is_file() or tmp_mp3.stat().st_size == 0:
                    err_msg = proc.stderr.decode("utf-8", errors="replace").strip() or "ffmpeg 代理转码失败"
                    return _err(f"代理音频转码失败: {err_msg}")
                os.replace(tmp_mp3, proxy_mp3)
            finally:
                if tmp_mp3.exists():
                    try:
                        tmp_mp3.unlink()
                    except OSError:
                        pass

        duration_sec = trk.duration_sec
        if not duration_sec or duration_sec <= 0:
            duration_sec = adapters.probe_audio_duration(str(ap)) or adapters.probe_audio_duration(str(proxy_mp3)) or 0.0

        peaks_b64 = ""
        peaks_per_sec = PREVIEW_PEAKS_PER_SEC
        peaks_count = 0
        if peaks_path.is_file():
            try:
                cached_peaks = json.loads(peaks_path.read_text(encoding="utf-8"))
                if (
                    isinstance(cached_peaks, dict)
                    and cached_peaks.get("version") == 2
                    and isinstance(cached_peaks.get("peaks_b64"), str)
                    and cached_peaks["peaks_b64"]
                ):
                    peaks_b64 = cached_peaks["peaks_b64"]
                    peaks_per_sec = int(cached_peaks.get("peaks_per_sec") or PREVIEW_PEAKS_PER_SEC)
                    peaks_count = int(cached_peaks.get("peaks_count") or len(base64.b64decode(peaks_b64)))
                    if (not duration_sec or duration_sec <= 0) and cached_peaks.get("duration_sec"):
                        duration_sec = float(cached_peaks["duration_sec"])
            except Exception:
                peaks_b64 = ""
                peaks_count = 0

        if not peaks_b64 and ffmpeg_bin:
            pcm_cmd = [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(proxy_mp3),
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(PREVIEW_PCM_SAMPLE_RATE),
                "-f",
                "s16le",
                "pipe:1",
            ]
            try:
                pcm_proc = subprocess.run(pcm_cmd, capture_output=True, timeout=120, creationflags=creationflags)
                if pcm_proc.returncode == 0 and pcm_proc.stdout:
                    raw_peaks = _compute_peaks_u8_from_pcm_s16le(
                        pcm_proc.stdout,
                        sample_rate=PREVIEW_PCM_SAMPLE_RATE,
                        peaks_per_sec=PREVIEW_PEAKS_PER_SEC,
                        max_points=PREVIEW_PEAKS_MAX_POINTS,
                    )
                    if raw_peaks:
                        peaks_b64 = base64.b64encode(raw_peaks).decode("ascii")
                        peaks_count = len(raw_peaks)
                        peaks_per_sec = PREVIEW_PEAKS_PER_SEC
                    if (not duration_sec or duration_sec <= 0) and len(pcm_proc.stdout) >= 2:
                        duration_sec = round((len(pcm_proc.stdout) / 2.0) / float(PREVIEW_PCM_SAMPLE_RATE), 3)
                    if peaks_b64:
                        models.atomic_write_json(
                            peaks_path,
                            {
                                "version": 2,
                                "cache_id": cache_id,
                                "duration_sec": duration_sec,
                                "peaks_per_sec": peaks_per_sec,
                                "peaks_count": peaks_count,
                                "peaks_b64": peaks_b64,
                            },
                        )
            except Exception:
                peaks_b64 = ""
                peaks_count = 0

        size_bytes = proxy_mp3.stat().st_size
        total_chunks = max(1, math.ceil(size_bytes / PREVIEW_CHUNK_SIZE))
        return _ok_json(
            {
                "ok": True,
                "cache_id": cache_id,
                "size_bytes": size_bytes,
                "chunk_size": PREVIEW_CHUNK_SIZE,
                "total_chunks": total_chunks,
                "duration_sec": round(float(duration_sec or 0.0), 3),
                "peaks_per_sec": peaks_per_sec,
                "peaks_count": peaks_count,
                "peaks_b64": peaks_b64,
                "cached": was_cached,
            }
        )

    def tool_app_get_audio_preview_chunk(self, args: Dict[str, Any]) -> Dict[str, Any]:
        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)
        cache_id = str(args.get("cache_id") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", cache_id):
            return _err(f"无效的 cache_id: {cache_id!r}")
        out_dir = Path(project.output_dir) if project.output_dir else proj_path.parent
        proxy_mp3 = out_dir / ".preview_cache" / f"{cache_id}_v2.mp3"
        if not proxy_mp3.is_file():
            return _err(f"预览缓存不存在: {cache_id}")

        raw_chunk_size = args.get("chunk_size")
        chunk_size = PREVIEW_CHUNK_SIZE
        if raw_chunk_size is not None:
            chunk_size = max(65536, min(4 * 1024 * 1024, int(raw_chunk_size)))
        chunk_index = int(args.get("chunk_index", 0))
        size_bytes = proxy_mp3.stat().st_size
        total_chunks = max(1, math.ceil(size_bytes / chunk_size))
        if chunk_index < 0 or chunk_index >= total_chunks:
            return _err(f"chunk_index 越界: {chunk_index} (total_chunks={total_chunks})")

        with open(proxy_mp3, "rb") as fp:
            fp.seek(chunk_index * chunk_size)
            data = fp.read(chunk_size)
        b64 = base64.b64encode(data).decode("ascii")
        return _ok_json(
            {
                "ok": True,
                "cache_id": cache_id,
                "chunk_index": chunk_index,
                "total_chunks": total_chunks,
                "size_bytes": len(data),
                "base64": b64,
            }
        )

    def tool_app_create_project(self, args: Dict[str, Any]) -> Dict[str, Any]:
        title = str(args.get("title") or "").strip()
        if not title:
            return _err("项目名称不能为空。")
        proj_id = str(args.get("project_id") or f"proj_{uuid.uuid4().hex[:8]}").strip()
        raw_out = str(args.get("output_dir") or "").strip()
        out_dir = Path(raw_out).expanduser().resolve() if raw_out else (self.data_dir / "projects" / proj_id).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        proj_path = out_dir / "project.json"
        if raw_out:
            self._save_settings({"last_output_dir": str(out_dir)})

        project = models.new_project(title=title, output_dir=str(out_dir), project_id=proj_id)
        if isinstance(args.get("video_config"), dict):
            project.video_config = models.VideoConfig.from_dict(args["video_config"])
        models.save_project(project, proj_path)
        self._record_project(project, proj_path)

        state = self._build_app_state(project_id=project.project_id)
        return _ok_json(state)

    def tool_app_select_project(self, args: Dict[str, Any]) -> Dict[str, Any]:
        proj_id = str(args.get("project_id") or "").strip()
        if not proj_id:
            return _err("app_select_project requires 'project_id'.")
        idx = self._load_index()
        found = any(p.get("project_id") == proj_id for p in idx["projects"])
        if not found:
            return _err(f"Project not registered: {proj_id}")
        idx["active_project_id"] = proj_id
        self._save_index(idx)
        return _ok_json(self._build_app_state(project_id=proj_id))

    def tool_app_delete_project(self, args: Dict[str, Any]) -> Dict[str, Any]:
        proj_id = str(args.get("project_id") or "").strip()
        if not proj_id:
            return _err("app_delete_project requires 'project_id'.")
        idx = self._load_index()
        idx["projects"] = [p for p in idx["projects"] if p.get("project_id") != proj_id]
        if idx.get("active_project_id") == proj_id:
            idx["active_project_id"] = idx["projects"][0]["project_id"] if idx["projects"] else ""
        self._save_index(idx)
        return _ok_json(self._build_app_state())

    def tool_app_upsert_track(self, args: Dict[str, Any]) -> Dict[str, Any]:
        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)

        track_id = str(args.get("track_id") or "").strip()
        existing = project.get_track(track_id) if track_id else None

        if existing is not None:
            if "title" in args and str(args["title"]).strip():
                existing.title = str(args["title"]).strip()
            if "subtitle" in args:
                existing.subtitle = str(args["subtitle"] or "").strip()
            if "audio_path" in args:
                new_audio = str(args["audio_path"] or "").strip()
                changed = new_audio != existing.audio_path
                existing.audio_path = new_audio
                if changed and new_audio and args.get("duration_sec") is None:
                    probed = adapters.probe_audio_duration(new_audio)
                    if probed is not None:
                        existing.duration_sec = probed
            if "cover_image_path" in args:
                new_cover = str(args["cover_image_path"] or "").strip()
                existing.cover_image_path = new_cover
                if new_cover:
                    self._maybe_auto_resize_canvas(project, new_cover)
            if "script_path" in args:
                existing.script_path = str(args["script_path"] or "").strip()
            if "duration_sec" in args and args["duration_sec"] is not None and str(args["duration_sec"]).strip() != "":
                existing.duration_sec = float(args["duration_sec"])
            if "order" in args and args["order"] is not None:
                existing.order = int(args["order"])
            target = existing
        else:
            title = str(args.get("title") or "").strip() or f"片段 {len(project.tracks) + 1}"
            new_id = track_id or f"trk_{uuid.uuid4().hex[:8]}"
            audio_path = str(args.get("audio_path") or "").strip()
            dur = args.get("duration_sec")
            if dur is not None and str(dur).strip() != "":
                dur_val: Optional[float] = float(dur)
            elif audio_path:
                dur_val = adapters.probe_audio_duration(audio_path)
            else:
                dur_val = None
            order = int(args["order"]) if args.get("order") is not None else len(project.tracks)
            target = models.Track(
                track_id=new_id,
                order=order,
                title=title,
                subtitle=str(args.get("subtitle") or "").strip(),
                audio_path=audio_path,
                duration_sec=dur_val,
                cover_image_path=str(args.get("cover_image_path") or "").strip(),
                script_path=str(args.get("script_path") or "").strip(),
                status="pending",
            )
            project.tracks.append(target)
            if target.cover_image_path:
                self._maybe_auto_resize_canvas(project, target.cover_image_path)

        project.tracks.sort(key=lambda t: t.order)
        for i, t in enumerate(project.tracks):
            t.order = i
        models.save_project(project, proj_path)

        return _ok_json({"ok": True, "track_id": target.track_id, "project": project.to_dict()})

    def tool_app_delete_track(self, args: Dict[str, Any]) -> Dict[str, Any]:
        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)
        track_id = str(args.get("track_id") or "").strip()
        before = len(project.tracks)
        project.tracks = [t for t in project.tracks if t.track_id != track_id]
        if len(project.tracks) == before:
            return _err(f"Track not found: {track_id!r}")
        for i, t in enumerate(sorted(project.tracks, key=lambda x: x.order)):
            t.order = i
        self._prune_unused_speaker_styles(project)
        models.save_project(project, proj_path)
        return _ok_json({"ok": True, "deleted_track_id": track_id, "project": project.to_dict()})

    def tool_app_reorder_tracks(self, args: Dict[str, Any]) -> Dict[str, Any]:
        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)
        project.tracks.sort(key=lambda t: t.order)

        track_ids = args.get("track_ids")
        if isinstance(track_ids, list) and track_ids:
            by_id = {t.track_id: t for t in project.tracks}
            reordered: List[models.Track] = []
            seen = set()
            for tid in track_ids:
                s = str(tid)
                if s in by_id and s not in seen:
                    reordered.append(by_id[s])
                    seen.add(s)
            for t in project.tracks:
                if t.track_id not in seen:
                    reordered.append(t)
            project.tracks = reordered
        else:
            tid = str(args.get("track_id") or "").strip()
            direction = str(args.get("direction") or "").strip().lower()
            pos = next((i for i, t in enumerate(project.tracks) if t.track_id == tid), -1)
            if pos < 0:
                return _err(f"Track not found: {tid!r}")
            if direction == "up" and pos > 0:
                project.tracks[pos - 1], project.tracks[pos] = project.tracks[pos], project.tracks[pos - 1]
            elif direction == "down" and pos < len(project.tracks) - 1:
                project.tracks[pos + 1], project.tracks[pos] = project.tracks[pos], project.tracks[pos + 1]

        for i, t in enumerate(project.tracks):
            t.order = i
        models.save_project(project, proj_path)
        return _ok_json({"ok": True, "project": project.to_dict()})

    def tool_app_read_image_preview(self, args: Dict[str, Any]) -> Dict[str, Any]:
        raw = str(args.get("path") or "").strip()
        if not raw:
            return _ok_json({"ok": False, "error": "未指定图片路径。"})
        p = Path(raw).expanduser()
        if not p.is_file():
            return _ok_json({"ok": False, "error": f"图片文件不存在：{p}"})
        ext = p.suffix.lower()
        mime = IMAGE_MIME_MAP.get(ext)
        if not mime:
            return _ok_json({"ok": False, "error": f"不支持的图片格式：{ext or '(无后缀)'}（支持 png/jpg/webp/gif/bmp）"})
        size = p.stat().st_size
        if size > MAX_PREVIEW_IMAGE_BYTES:
            mb = round(size / (1024 * 1024), 2)
            return _ok_json({"ok": False, "error": f"图片体积过大（{mb} MB > 4 MB），已跳过内联预览。"})
        data = p.read_bytes()
        b64 = base64.b64encode(data).decode("ascii")
        return _ok_json(
            {
                "ok": True,
                "path": str(p.resolve()),
                "filename": p.name,
                "mime": mime,
                "bytes": size,
                "data_url": f"data:{mime};base64,{b64}",
            }
        )

    def tool_app_import_script(self, args: Dict[str, Any]) -> Dict[str, Any]:
        res = self._act_import_script(args)
        if res.get("isError"):
            return res
        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)
        sc = dict(res["structuredContent"])
        sc["project"] = project.to_dict()
        return _ok_json(sc)

    def tool_app_align_track(self, args: Dict[str, Any]) -> Dict[str, Any]:
        res = self._act_align_anchors(args)
        if res.get("isError"):
            return res
        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)
        sc = dict(res["structuredContent"])
        sc["project"] = project.to_dict()
        return _ok_json(sc)

    def tool_app_align_track_qwen(self, args: Dict[str, Any]) -> Dict[str, Any]:
        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)

        track_id = str(args.get("track_id") or "").strip()
        track = project.get_track(track_id)
        if track is None:
            return _err(f"Track not found: {track_id!r}")
        if not track.audio_path or not Path(track.audio_path).is_file():
            return _err("该片段未绑定有效的音频文件，无法执行 Qwen3 精准打轴。")
        if not track.cues:
            return _err("请先导入字幕文本后再执行 AI 精准打轴。")

        settings = self._load_settings()
        eff_ffmpeg = self._effective_ffmpeg(args.get("custom_ffmpeg"))
        media = video_muxer.detect_media_tools(custom_ffmpeg=eff_ffmpeg)

        aligner_py = str(args.get("aligner_python") or settings.get("aligner_python") or "").strip()
        model_path = str(args.get("aligner_model_path") or settings.get("aligner_model_path") or "").strip()
        language = str(args.get("language") or "Japanese").strip() or "Japanese"
        duration_sec = args.get("duration_sec")

        def _runner(progress_cb: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
            aligner = adapters.QwenForcedAligner(
                aligner_python=aligner_py,
                model_path=model_path,
                ffmpeg_path=media.get("ffmpeg_path"),
                ffprobe_path=media.get("ffprobe_path"),
            )
            proj_bg = models.load_project(proj_path)
            trk_bg = proj_bg.get_track(track_id)
            if trk_bg is None:
                raise RuntimeError(f"Track not found: {track_id!r}")
            eff_dur = float(duration_sec) if duration_sec is not None else trk_bg.duration_sec
            aligned_cues = aligner.align(
                audio_path=trk_bg.audio_path or None,
                cues=trk_bg.cues,
                duration_sec=eff_dur,
                language=language,
                progress_cb=progress_cb,
            )
            trk_bg.cues = aligned_cues
            if aligner.last_run_info.get("duration_sec"):
                trk_bg.duration_sec = float(aligner.last_run_info["duration_sec"])
            elif eff_dur is not None:
                trk_bg.duration_sec = eff_dur
            trk_bg.status = "aligned"
            self._prune_unused_speaker_styles(proj_bg)
            models.save_project(proj_bg, proj_path)

            timeline = [c for c in aligned_cues if c.cue_type != "heading"]
            info = aligner.last_run_info
            stats = {
                "project_path": str(proj_path),
                "track_id": trk_bg.track_id,
                "device": info.get("device", "unknown"),
                "elapsed_sec": info.get("elapsed_sec", 0.0),
                "segment_count": info.get("segment_count", 1),
                "aligned_count": info.get("aligned_count", len(timeline)),
                "matched_cues": info.get("matched_cues", 0),
                "matched_tokens": info.get("matched_tokens", 0),
                "skipped_count": info.get("skipped_count", 0),
                "total_timeline_cues": len(timeline),
                "first_start_sec": timeline[0].start_sec if timeline else None,
                "last_end_sec": timeline[-1].end_sec if timeline else None,
            }
            seg_info = f" · {stats['segment_count']}段" if stats["segment_count"] > 1 else ""
            hit_info = (
                f" · 命中 {stats['matched_cues']}/{stats['total_timeline_cues']} 条"
                if stats["matched_tokens"] > 0
                else ""
            )
            msg = (
                f"Qwen3 对齐完成：{stats['aligned_count']} 条{hit_info}"
                f" · {stats['device']} · {float(stats['elapsed_sec'] or 0):.1f}s{seg_info}"
            )
            return {"message": msg, "stats": stats, "project": proj_bg.to_dict()}

        return self._try_start_ai_job(
            kind="align_qwen",
            label="Qwen3 精准打轴",
            project_id=project.project_id,
            track_id=track.track_id,
            runner=_runner,
        )

    def tool_app_get_ai_job_status(self, args: Dict[str, Any]) -> Dict[str, Any]:
        req_job_id = str(args.get("job_id") or "").strip()
        with self._ai_job_lock:
            job: Optional[Dict[str, Any]] = None
            if req_job_id:
                job = self._ai_jobs.get(req_job_id)
            elif self._active_ai_job_id:
                job = self._ai_jobs.get(self._active_ai_job_id)
            elif self._ai_jobs:
                job = next(reversed(self._ai_jobs.values()))

            if job is None:
                return _ok_json(
                    {
                        "ok": True,
                        "active": False,
                        "job_id": "",
                        "kind": "",
                        "label": "",
                        "status": "idle",
                        "percent": 0,
                        "indeterminate": False,
                        "done": 0,
                        "total": 0,
                        "message": "",
                        "elapsed_sec": 0.0,
                        "stats": None,
                        "error": "",
                    }
                )

            is_running = job.get("status") == "running"
            elapsed = (
                round(max(0.0, time.monotonic() - float(job["started_at"])), 2)
                if is_running
                else float(job.get("elapsed_sec") or 0.0)
            )
            payload: Dict[str, Any] = {
                "ok": True,
                "active": is_running,
                "job_id": job["job_id"],
                "kind": job["kind"],
                "label": job["label"],
                "project_id": job.get("project_id", ""),
                "track_id": job.get("track_id", ""),
                "status": job["status"],
                "percent": int(job.get("percent") or 0),
                "indeterminate": bool(job.get("indeterminate", False)),
                "done": int(job.get("done") or 0),
                "total": int(job.get("total") or 0),
                "message": str(job.get("message") or ""),
                "elapsed_sec": elapsed,
                "stats": job.get("stats"),
                "error": str(job.get("error") or ""),
            }
            if job.get("status") == "done" and job.get("project") is not None:
                payload["project"] = job["project"]
            return _ok_json(payload)

    def tool_app_update_cues(self, args: Dict[str, Any]) -> Dict[str, Any]:
        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)
        track_id = str(args.get("track_id") or "").strip()
        track = project.get_track(track_id)
        if track is None:
            return _err(f"Track not found: {track_id!r}")

        if isinstance(args.get("cues"), list):
            track.cues = [models.SubtitleCue.from_dict(c) for c in args["cues"] if isinstance(c, dict)]
        elif isinstance(args.get("updates"), list):
            by_idx = {c.index: c for c in track.cues}
            for u in args["updates"]:
                if not isinstance(u, dict) or "index" not in u:
                    continue
                cue = by_idx.get(int(u["index"]))
                if cue is None:
                    continue
                if "speaker" in u:
                    cue.speaker = str(u["speaker"] or "").strip()
                if "text_ja" in u:
                    cue.text_ja = str(u["text_ja"] or "")
                if "text_zh" in u:
                    cue.text_zh = str(u["text_zh"] or "")
                if "cue_type" in u and u["cue_type"] in models.VALID_CUE_TYPES:
                    cue.cue_type = str(u["cue_type"])
                ts_changed = False
                if "start_sec" in u:
                    cue.start_sec = None if u["start_sec"] in (None, "") else round(float(u["start_sec"]), 3)
                    ts_changed = True
                if "end_sec" in u:
                    cue.end_sec = None if u["end_sec"] in (None, "") else round(float(u["end_sec"]), 3)
                    ts_changed = True
                if ts_changed:
                    cue.timestamp_source = "manual"
        else:
            return _err("app_update_cues requires 'updates' or 'cues'.")

        speakers = [c.speaker for c in track.cues if c.cue_type == "dialogue" and c.speaker]
        project.ensure_speaker_styles(speakers)
        models.save_project(project, proj_path)
        return _ok_json({"ok": True, "track_id": track.track_id, "project": project.to_dict()})

    def tool_app_update_config(self, args: Dict[str, Any]) -> Dict[str, Any]:
        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)

        if isinstance(args.get("video_config"), dict):
            merged = project.video_config.to_dict()
            merged.update(args["video_config"])
            project.video_config = models.VideoConfig.from_dict(merged)

        if isinstance(args.get("speaker_styles"), dict):
            for spk, st in args["speaker_styles"].items():
                if isinstance(st, dict) and str(spk).strip():
                    base = project.speaker_styles.get(spk, models.SpeakerStyle()).to_dict()
                    base.update(st)
                    project.speaker_styles[str(spk).strip()] = models.SpeakerStyle.from_dict(base)

        models.save_project(project, proj_path)
        return _ok_json({"ok": True, "project": project.to_dict()})

    def tool_app_export_ass(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return self._act_export_ass(args)

    def tool_app_render_video(self, args: Dict[str, Any]) -> Dict[str, Any]:
        dry_run = bool(args.get("dry_run", False))
        if dry_run:
            res = self._act_render_video(args)
            if res.get("isError"):
                return res
            proj_path = self._resolve_project_path(args)
            project = models.load_project(proj_path)
            sc = dict(res["structuredContent"])
            sc["project"] = project.to_dict()
            return _ok_json(sc)

        proj_path = self._resolve_project_path(args)
        project = models.load_project(proj_path)
        track_id = str(args.get("track_id") or "").strip()
        if track_id and project.get_track(track_id) is None:
            return _err(f"Track not found: {track_id!r}")
        if not track_id and not project.tracks:
            return _err("Project has no tracks to render.")

        render_args = dict(args)

        def _runner(progress_cb: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
            res = self._act_render_video(render_args, progress_cb=progress_cb)
            if res.get("isError"):
                msg = (res.get("content") or [{}])[0].get("text") or "渲染 MP4 失败"
                raise RuntimeError(msg)
            sc = dict(res["structuredContent"])
            if not sc.get("ok"):
                err_detail = sc.get("error") or sc.get("stderr_tail") or "ffmpeg 压制失败"
                raise RuntimeError(err_detail)
            proj_after = models.load_project(proj_path)
            out_path = sc.get("output_path") or (sc.get("concat") or {}).get("output_path") or ""
            return {
                "message": f"MP4 渲染完成：{Path(out_path).name if out_path else out_path}",
                "stats": sc,
                "project": proj_after.to_dict(),
            }

        return self._try_start_ai_job(
            kind="render_mp4",
            label="渲染 MP4",
            project_id=project.project_id,
            track_id=track_id,
            runner=_runner,
        )

    # ---- JSON-RPC 2.0 Dispatcher ----

    def list_tools_payload(self) -> List[Dict[str, Any]]:
        """Expose 2 public tools for the model + app-only tools for the MCP App UI."""
        app_only = {"ui": {"visibility": ["app"]}}
        return [
            {
                "name": "open_video_studio",
                "title": "视频助手",
                "description": "Open the Video & Subtitle Studio side pane / global view for multi-track bilingual subtitle editing and 1080p video rendering.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "description": "Optional project_id to focus."},
                    },
                },
                "_meta": {
                    "ui": {"resourceUri": APP_URI},
                    "com.google.antigravity/ui": {
                        "entrypoints": [
                            {"type": "aux_pane", "title": "视频助手"},
                            {"type": "global", "title": "视频助手"},
                        ]
                    },
                },
            },
            {
                "name": "video_run",
                "title": "Run Video Studio Action",
                "description": (
                    "Unified action entrypoint for antigravity-video-helper: "
                    "check_env, create_project, add_track, import_script, align_anchors, align_qwen, export_ass, render_video."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": list(SUPPORTED_ACTIONS),
                            "description": "Action to execute.",
                        },
                        "project_path": {"type": "string", "description": "Path to project.json or its parent directory."},
                        "project_id": {"type": "string", "description": "Optional project_id."},
                        "title": {"type": "string", "description": "Project or track title."},
                        "output_dir": {"type": "string", "description": "Output directory for create_project."},
                        "video_config": {"type": "object", "description": "Optional VideoConfig overrides."},
                        "track_id": {"type": "string", "description": "Target track_id."},
                        "order": {"type": "integer", "description": "Track order index."},
                        "audio_path": {"type": "string", "description": "Audio file path."},
                        "duration_sec": {"type": "number", "description": "Explicit audio duration in seconds."},
                        "cover_image_path": {"type": "string", "description": "Static cover image path for the track."},
                        "script_path": {"type": "string", "description": "Transcript/script file path."},
                        "script_text": {"type": "string", "description": "Inline transcript/script text."},
                        "force_format": {"type": "string", "description": "Optional parser format override."},
                        "min_duration": {"type": "number", "description": "Min cue duration in seconds."},
                        "max_duration": {"type": "number", "description": "Max cue duration in seconds."},
                        "gap_sec": {"type": "number", "description": "Gap between consecutive cues in seconds."},
                        "output_path": {"type": "string", "description": "Explicit output .ass or .mp4 path."},
                        "ass_path": {"type": "string", "description": "Explicit input .ass path for render_video."},
                        "bilingual": {"type": "boolean", "description": "Enable bilingual ASS output."},
                        "show_track_heading": {"type": "boolean", "description": "Show track heading card at start."},
                        "include_section_headings": {"type": "boolean", "description": "Also emit section headings."},
                        "show_speaker_prefix": {"type": "boolean", "description": "Prefix dialogue with speaker name."},
                        "dry_run": {"type": "boolean", "description": "Return ffmpeg commands without executing."},
                        "reencode": {"type": "boolean", "description": "Re-encode during multi-track concat."},
                        "custom_ffmpeg": {"type": "string", "description": "Optional custom ffmpeg executable path."},
                        "language": {"type": "string", "description": "Alignment language for align_qwen (default Japanese)."},
                    },
                    "required": ["action"],
                },
            },
            # ---- App-only private UI tools ----
            {
                "name": "app_get_state",
                "title": "Get Studio State",
                "description": "Internal app tool: return environment status, settings, project list, and active project.",
                "inputSchema": {"type": "object", "properties": {"project_id": {"type": "string"}}},
                "_meta": app_only,
            },
            {
                "name": "app_save_settings",
                "title": "Save Studio Settings",
                "description": "Internal app tool: atomically save global settings such as custom_ffmpeg and last_*_dir.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "custom_ffmpeg": {"type": "string"},
                        "last_output_dir": {"type": "string"},
                        "last_audio_dir": {"type": "string"},
                        "last_image_dir": {"type": "string"},
                        "last_script_dir": {"type": "string"},
                        "aligner_python": {"type": "string"},
                        "aligner_model_path": {"type": "string"},
                    },
                },
                "_meta": app_only,
            },
            {
                "name": "app_pick_and_import_audio",
                "title": "Pick & Import Audio",
                "description": "Internal app tool: open native multi-select audio dialog and create tracks.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "project_path": {"type": "string"},
                        "initial_dir": {"type": "string"},
                    },
                },
                "_meta": app_only,
            },
            {
                "name": "app_import_audio_paths",
                "title": "Import Audio Paths",
                "description": "Internal app tool: batch-create tracks from local audio file paths.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "project_path": {"type": "string"},
                        "audio_paths": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["audio_paths"],
                },
                "_meta": app_only,
            },
            {
                "name": "app_pick_file",
                "title": "Pick Local File/Dir",
                "description": "Internal app tool: open native single file/directory picker.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": ["image", "script", "audio", "dir", "exe"]},
                        "initial_dir": {"type": "string"},
                    },
                    "required": ["kind"],
                },
                "_meta": app_only,
            },
            {
                "name": "app_save_dropped_asset",
                "title": "Save Dropped Asset",
                "description": "Internal app tool: atomically save dropped small image (<=8MB) or script (<=2MB).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "project_path": {"type": "string"},
                        "track_id": {"type": "string"},
                        "kind": {"type": "string", "enum": ["image", "script"]},
                        "filename": {"type": "string"},
                        "content_base64": {"type": "string"},
                        "content_text": {"type": "string"},
                    },
                    "required": ["kind", "filename"],
                },
                "_meta": app_only,
            },
            {
                "name": "app_prepare_audio_preview",
                "title": "Prepare Audio Preview",
                "description": "Internal app tool: generate cached 32kbps mono MP3 proxy and 800 waveform peaks for a track.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "project_path": {"type": "string"},
                        "track_id": {"type": "string"},
                        "custom_ffmpeg": {"type": "string"},
                    },
                    "required": ["track_id"],
                },
                "_meta": app_only,
            },
            {
                "name": "app_get_audio_preview_chunk",
                "title": "Get Audio Preview Chunk",
                "description": "Internal app tool: read a base64 chunk (default 1.5MB) of the cached proxy MP3.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "project_path": {"type": "string"},
                        "cache_id": {"type": "string"},
                        "chunk_index": {"type": "integer"},
                        "chunk_size": {"type": "integer"},
                    },
                    "required": ["cache_id", "chunk_index"],
                },
                "_meta": app_only,
            },
            {
                "name": "app_create_project",
                "title": "Create Studio Project",
                "description": "Internal app tool: create and select a new project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "output_dir": {"type": "string"},
                        "project_id": {"type": "string"},
                        "video_config": {"type": "object"},
                    },
                    "required": ["title"],
                },
                "_meta": app_only,
            },
            {
                "name": "app_select_project",
                "title": "Select Studio Project",
                "description": "Internal app tool: switch active project.",
                "inputSchema": {"type": "object", "properties": {"project_id": {"type": "string"}}, "required": ["project_id"]},
                "_meta": app_only,
            },
            {
                "name": "app_delete_project",
                "title": "Delete Studio Project",
                "description": "Internal app tool: remove project from index.",
                "inputSchema": {"type": "object", "properties": {"project_id": {"type": "string"}}, "required": ["project_id"]},
                "_meta": app_only,
            },
            {
                "name": "app_upsert_track",
                "title": "Upsert Track",
                "description": "Internal app tool: add or update a track in the active project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "project_path": {"type": "string"},
                        "track_id": {"type": "string"},
                        "title": {"type": "string"},
                        "subtitle": {"type": "string"},
                        "audio_path": {"type": "string"},
                        "cover_image_path": {"type": "string"},
                        "script_path": {"type": "string"},
                        "duration_sec": {"type": "number"},
                        "order": {"type": "integer"},
                    },
                },
                "_meta": app_only,
            },
            {
                "name": "app_delete_track",
                "title": "Delete Track",
                "description": "Internal app tool: delete a track from the active project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "project_path": {"type": "string"},
                        "track_id": {"type": "string"},
                    },
                    "required": ["track_id"],
                },
                "_meta": app_only,
            },
            {
                "name": "app_reorder_tracks",
                "title": "Reorder Tracks",
                "description": "Internal app tool: reorder tracks by track_ids list or track_id + direction.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "project_path": {"type": "string"},
                        "track_ids": {"type": "array", "items": {"type": "string"}},
                        "track_id": {"type": "string"},
                        "direction": {"type": "string", "enum": ["up", "down"]},
                    },
                },
                "_meta": app_only,
            },
            {
                "name": "app_read_image_preview",
                "title": "Read Image Preview",
                "description": "Internal app tool: read local cover image (<= 4 MB) as base64 Data URL.",
                "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
                "_meta": app_only,
            },
            {
                "name": "app_import_script",
                "title": "Import Script",
                "description": "Internal app tool: parse script_path or script_text into track cues.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "project_path": {"type": "string"},
                        "track_id": {"type": "string"},
                        "script_path": {"type": "string"},
                        "script_text": {"type": "string"},
                        "force_format": {"type": "string"},
                    },
                    "required": ["track_id"],
                },
                "_meta": app_only,
            },
            {
                "name": "app_align_track",
                "title": "Align Track Anchors",
                "description": "Internal app tool: run AnchorInterpolateAligner on a track.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "project_path": {"type": "string"},
                        "track_id": {"type": "string"},
                        "duration_sec": {"type": "number"},
                        "min_duration": {"type": "number"},
                        "max_duration": {"type": "number"},
                        "gap_sec": {"type": "number"},
                    },
                    "required": ["track_id"],
                },
                "_meta": app_only,
            },
            {
                "name": "app_align_track_qwen",
                "title": "Align Track (Qwen3)",
                "description": "Internal app tool: start async local Qwen3-ForcedAligner-0.6B job on a track.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "project_path": {"type": "string"},
                        "track_id": {"type": "string"},
                        "language": {"type": "string"},
                        "duration_sec": {"type": "number"},
                    },
                    "required": ["track_id"],
                },
                "_meta": app_only,
            },
            {
                "name": "app_get_ai_job_status",
                "title": "Get AI Job Status",
                "description": "Internal app tool: poll status/progress of active or recent local AI model job.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "job_id": {"type": "string"},
                    },
                },
                "_meta": app_only,
            },
            {
                "name": "app_update_cues",
                "title": "Update Track Cues",
                "description": "Internal app tool: batch or single-cue update for text/speaker/timestamps.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "project_path": {"type": "string"},
                        "track_id": {"type": "string"},
                        "updates": {"type": "array", "items": {"type": "object"}},
                        "cues": {"type": "array", "items": {"type": "object"}},
                    },
                    "required": ["track_id"],
                },
                "_meta": app_only,
            },
            {
                "name": "app_update_config",
                "title": "Update Project Config",
                "description": "Internal app tool: update video_config and/or speaker_styles.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "project_path": {"type": "string"},
                        "video_config": {"type": "object"},
                        "speaker_styles": {"type": "object"},
                    },
                },
                "_meta": app_only,
            },
            {
                "name": "app_export_ass",
                "title": "Export Track ASS",
                "description": "Internal app tool: export UTF-8 BOM ASS subtitle file for a track.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "project_path": {"type": "string"},
                        "track_id": {"type": "string"},
                        "output_path": {"type": "string"},
                        "bilingual": {"type": "boolean"},
                        "show_track_heading": {"type": "boolean"},
                    },
                    "required": ["track_id"],
                },
                "_meta": app_only,
            },
            {
                "name": "app_render_video",
                "title": "Render Video",
                "description": "Internal app tool: render single track or concat full episode (supports dry_run).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "project_path": {"type": "string"},
                        "track_id": {"type": "string"},
                        "output_path": {"type": "string"},
                        "dry_run": {"type": "boolean"},
                        "reencode": {"type": "boolean"},
                        "custom_ffmpeg": {"type": "string"},
                    },
                },
                "_meta": app_only,
            },
        ]

    def process_message(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        req_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        if req_id is None:
            return None

        if method == "initialize":
            proto = params.get("protocolVersion") or "2025-03-26"
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}, "resources": {}},
                    "serverInfo": SERVER_INFO,
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "resources/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "resources": [
                        {
                            "uri": APP_URI,
                            "name": "视频助手面板",
                            "description": "Multi-track bilingual subtitle & 1080p video studio workbench.",
                            "mimeType": "text/html;profile=mcp-app",
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                },
            }

        if method == "resources/read":
            uri = params.get("uri")
            if uri != APP_URI:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Unknown resource URI: {uri}"}}
            html_path = self._get_html_path()
            if not html_path.is_file():
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": f"UI HTML not found: {html_path}"}}
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "contents": [
                        {
                            "uri": APP_URI,
                            "mimeType": "text/html;profile=mcp-app",
                            "text": html_path.read_text(encoding="utf-8"),
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                },
            }

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.list_tools_payload()}}

        if method == "tools/call":
            name = params.get("name", "")
            args = params.get("arguments") or {}
            dispatch = {
                "open_video_studio": self.tool_open_video_studio,
                "video_run": self.tool_video_run,
                "app_get_state": self.tool_app_get_state,
                "app_save_settings": self.tool_app_save_settings,
                "app_pick_and_import_audio": self.tool_app_pick_and_import_audio,
                "app_import_audio_paths": self.tool_app_import_audio_paths,
                "app_pick_file": self.tool_app_pick_file,
                "app_save_dropped_asset": self.tool_app_save_dropped_asset,
                "app_prepare_audio_preview": self.tool_app_prepare_audio_preview,
                "app_get_audio_preview_chunk": self.tool_app_get_audio_preview_chunk,
                "app_create_project": self.tool_app_create_project,
                "app_select_project": self.tool_app_select_project,
                "app_delete_project": self.tool_app_delete_project,
                "app_upsert_track": self.tool_app_upsert_track,
                "app_delete_track": self.tool_app_delete_track,
                "app_reorder_tracks": self.tool_app_reorder_tracks,
                "app_read_image_preview": self.tool_app_read_image_preview,
                "app_import_script": self.tool_app_import_script,
                "app_align_track": self.tool_app_align_track,
                "app_align_track_qwen": self.tool_app_align_track_qwen,
                "app_get_ai_job_status": self.tool_app_get_ai_job_status,
                "app_update_cues": self.tool_app_update_cues,
                "app_update_config": self.tool_app_update_config,
                "app_export_ass": self.tool_app_export_ass,
                "app_render_video": self.tool_app_render_video,
            }
            handler = dispatch.get(name)
            if not handler:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}}
            try:
                res = handler(args)
                return {"jsonrpc": "2.0", "id": req_id, "result": res}
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": _err(f"Tool error: {exc}"),
                }

        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}

    def handle_request(self, msg: Dict[str, Any]) -> None:
        resp = self.process_message(msg)
        if resp is not None:
            _send(resp)


def main() -> None:
    parser_cli = argparse.ArgumentParser(description="Antigravity Video Helper MCP App Server")
    parser_cli.add_argument("--plugin-root", default=str(PLUGIN_ROOT_DEFAULT))
    parser_cli.add_argument("--data-dir", default=None)
    args, _ = parser_cli.parse_known_args()

    plugin_root = Path(args.plugin_root).resolve()
    data_dir = (
        Path(args.data_dir).resolve()
        if args.data_dir
        else Path.home() / ".gemini" / "antigravity" / "plugin_data" / "antigravity-video-helper"
    )
    server = VideoStudioServer(plugin_root, data_dir)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        server.handle_request(msg)


if __name__ == "__main__":
    main()
